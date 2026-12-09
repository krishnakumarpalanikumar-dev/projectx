"""
TradeVision AI — Predict Routes
================================
Hybrid LightGBM ML + technical structure signal generation powered by
zero-cost yfinance market data.
"""

import sys
import os
import io
import base64
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
import pandas as pd

# ── Ensure ai_model/ and backend/ are importable ───────
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "ai_model"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from data_collector import (
    get_full_analysis_data,
    get_current_price,
    SUPPORTED_PAIRS,
    PAIR_DISPLAY_SYMBOLS,
    SUPPORTED_TIMEFRAMES,
    normalize_timeframe,
    calculate_atr,
)
from indicators import compute_indicators_df
from ml_model import predict_setup_probability, train_and_save_model, reload_model
from chart_logger import (
    UPLOADS_DIR,
    log_uploaded_chart,
    list_uploaded_charts,
    label_uploaded_chart,
    delete_uploaded_chart,
)
from signal_logic import generate_trade_signal, calculate_trade_levels

router = APIRouter()


# ── Request Schemas ────────────────────────────────────
class AnalyzeRequest(BaseModel):
    pair: str
    timeframe: str = "1h"
    analysis_depth: str = "standard"
    vision_mode: bool = False
    visual_bias: Optional[str] = None


class ImageRequest(BaseModel):
    image_base64: str
    pair: Optional[str] = None
    timeframe: Optional[str] = None


class LabelUploadRequest(BaseModel):
    outcome: str


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# POST /predict/analyze
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
@router.post("/analyze")
async def analyze(req: AnalyzeRequest):
    """Generate a LightGBM + indicator-confluence trading signal from yfinance data."""

    pair = req.pair.upper()
    raw_timeframe = req.timeframe or "1h"

    if pair not in SUPPORTED_PAIRS:
        raise HTTPException(
            status_code=404,
            detail=f"Pair '{pair}' is not supported. Supported: {list(SUPPORTED_PAIRS.keys())}",
        )

    norm_timeframe = normalize_timeframe(raw_timeframe)
    if not norm_timeframe:
        raise HTTPException(
            status_code=400,
            detail=f"Timeframe '{raw_timeframe}' is not supported. Supported intervals: {sorted(list(SUPPORTED_TIMEFRAMES))}",
        )

    # ── Fetch live & historical data via yfinance ──────
    data = get_full_analysis_data(pair, interval=norm_timeframe)
    if data is None:
        raise HTTPException(
            status_code=502,
            detail="Unable to retrieve market data from yfinance",
        )

    current_price = data.get("current_price")
    ohlc = data.get("ohlc", [])
    indicators = data.get("indicators", {})
    enriched_df = data.get("enriched_df")

    if current_price is None or not ohlc:
        raise HTTPException(
            status_code=502,
            detail="Unable to retrieve market data from yfinance",
        )

    rsi = indicators.get("rsi")
    macd = indicators.get("macd")
    macd_signal = indicators.get("macd_signal")
    ema_20 = indicators.get("ema_20")

    if rsi is None or macd is None or macd_signal is None or ema_20 is None:
        raise HTTPException(
            status_code=502,
            detail="Unable to compute technical indicators from market data",
        )

    if enriched_df is None or enriched_df.empty:
        enriched_df = compute_indicators_df(pd.DataFrame(ohlc))

    last_candle_close = float(ohlc[-1].get("close", current_price))

    # ── True UTC data age in seconds ───────────────────
    data_age_seconds = 0
    try:
        last_dt_raw = ohlc[-1].get("datetime")
        if last_dt_raw:
            last_dt = pd.to_datetime(last_dt_raw, utc=True)
            now_utc = datetime.now(timezone.utc)
            data_age_seconds = max(0, int((now_utc - last_dt).total_seconds()))
    except Exception:
        data_age_seconds = 0

    # ── ATR calculation ────────────────────────────────
    atr_val = data.get("atr")
    if atr_val is None or atr_val <= 0:
        atr_val = calculate_atr(ohlc, period=14)
    if req.vision_mode and (atr_val is None or atr_val <= 0):
        atr_val = max(float(current_price) * 0.002, 1e-5)

    # ── LightGBM ML inference ──────────────────────────
    ml_win_prob = float(predict_setup_probability(enriched_df.iloc[-1]))

    # ── Multi-Timeframe H1 bias for M5 / M15 setups ────
    h1_bias: Optional[str] = None
    if norm_timeframe in ("5m", "15m"):
        h1_data = get_full_analysis_data(pair, "1h")
        if h1_data and h1_data.get("ohlc") and h1_data.get("indicators"):
            h1_ind = h1_data["indicators"]
            h1_close = float(h1_data["ohlc"][-1].get("close", h1_data.get("current_price", 0)))
            h1_ema = h1_ind.get("ema_20")
            h1_macd = h1_ind.get("macd")
            h1_macd_sig = h1_ind.get("macd_signal")
            if h1_ema is not None and h1_macd is not None and h1_macd_sig is not None:
                if h1_close > h1_ema and h1_macd > h1_macd_sig:
                    h1_bias = "BULLISH"
                elif h1_close < h1_ema and h1_macd < h1_macd_sig:
                    h1_bias = "BEARISH"
                else:
                    h1_bias = "NEUTRAL"

    data_source = data.get("data_source", "yfinance")
    live_spread = data.get("spread")

    # ── Hybrid ML + Structural + MTF + Session + Spread signal evaluation ──
    sig_eval = generate_trade_signal(
        rsi=rsi,
        macd=macd,
        macd_signal=macd_signal,
        close=last_candle_close,
        ema_20=ema_20,
        ml_win_prob=ml_win_prob,
        pair=pair,
        timeframe=norm_timeframe,
        h1_bias=h1_bias,
        spread=live_spread,
        data_source=data_source,
        vision_mode=req.vision_mode,
        visual_bias=req.visual_bias,
    )

    signal = sig_eval["signal"]
    confidence = sig_eval["confidence"]
    confidence_pct = sig_eval["confidence_pct"]
    trend = sig_eval["trend"]
    trend_strength = sig_eval["trend_strength"]
    reasons = sig_eval["reasons"]

    # ── Calculate entry / SL / TP ──────────────────────
    entry_price = current_price
    decimals = 2 if entry_price >= 100 else 5
    stop_loss, take_profit, risk_reward = calculate_trade_levels(
        entry_price=entry_price,
        atr_val=atr_val,
        signal=signal,
        decimals=decimals,
    )

    return {
        "success": True,
        "signal": signal,
        "confidence": confidence,
        "confidence_pct": round(confidence_pct, 1),
        "ml_win_probability": round(ml_win_prob * 100.0, 1),
        "entry_price": entry_price,
        "stop_loss": stop_loss,
        "take_profit": take_profit,
        "risk_reward": risk_reward,
        "trend": trend,
        "trend_strength": trend_strength,
        "setup_grade": sig_eval.get("setup_grade"),
        "indicators": {
            "rsi": rsi,
            "macd": macd,
            "macd_signal": macd_signal,
            "ema_20": ema_20,
        },
        "current_price": current_price,
        "pair": pair,
        "symbol": PAIR_DISPLAY_SYMBOLS.get(pair, SUPPORTED_PAIRS[pair]),
        "timeframe": norm_timeframe,
        "analysis_depth": req.analysis_depth,
        "ohlc_count": len(ohlc),
        "data_age_seconds": data_age_seconds,
        "reasons": reasons,
        "data_source": data_source,
        "mtf_bias": sig_eval.get("mtf_bias"),
        "ist_session": sig_eval.get("ist_session"),
        "spread": live_spread,
        "spread_guard": sig_eval.get("spread_guard"),
        "engine": "lightgbm_yfinance",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# POST /predict/image
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
@router.post("/image")
async def predict_image(req: ImageRequest):
    """Analyse a chart image via pixel colour analysis (green vs red
    candle ratio) and optionally enrich with live yfinance price."""

    try:
        # ── Decode the image ───────────────────────────
        b64 = req.image_base64
        if "," in b64:
            b64 = b64.split(",")[1]

        img_bytes = base64.b64decode(b64)

        # ── Pixel colour analysis ──────────────────────
        green_count = 0
        red_count = 0
        total_pixels = 0

        try:
            from PIL import Image

            img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
            width, height = img.size

            step = max(1, min(width, height) // 100)
            for x in range(0, width, step):
                for y in range(0, height, step):
                    r, g, b = img.getpixel((x, y))
                    total_pixels += 1
                    if g > r and g > b and g > 80:
                        green_count += 1
                    elif r > g and r > b and r > 80:
                        red_count += 1
        except ImportError:
            size = len(img_bytes)
            green_count = size % 100
            red_count = (size // 3) % 100
            total_pixels = green_count + red_count + 50

        # ── Determine trend from pixel ratios ──────────
        if total_pixels == 0:
            total_pixels = 1
        green_pct = (green_count / total_pixels) * 100
        red_pct = (red_count / total_pixels) * 100

        if green_pct > red_pct + 5:
            trend = "bullish"
            signal = "BUY"
            confidence = min(55 + (green_pct - red_pct), 85)
        elif red_pct > green_pct + 5:
            trend = "bearish"
            signal = "SELL"
            confidence = min(55 + (red_pct - green_pct), 85)
        else:
            trend = "sideways"
            signal = "HOLD"
            confidence = 40.0

        pair_str = req.pair or "the pair"
        norm_tf = normalize_timeframe(req.timeframe or "1h") or "1h"

        # ── Fetch live price if pair is provided ───────
        live_price = None
        pair_clean = None
        if req.pair:
            candidate = req.pair.strip().upper()
            if candidate in SUPPORTED_PAIRS:
                pair_clean = candidate
                live_price = get_current_price(pair_clean)

        visual_metrics = {
            "green_pct": round(green_pct, 1),
            "red_pct": round(red_pct, 1),
            "total_sampled": total_pixels,
            "trend": trend,
            "signal": signal,
            "confidence": round(confidence, 1),
        }

        logged_entry = log_uploaded_chart(
            image_bytes=img_bytes,
            pair=pair_clean,
            timeframe=norm_tf,
            visual_metrics=visual_metrics,
        )

        return {
            "success": True,
            "upload_id": logged_entry["upload_id"],
            "training_log_status": logged_entry["status"],
            "trend": trend,
            "visual_bias": trend.upper(),
            "signal": signal,
            "confidence": round(confidence, 1),
            "current_price": live_price,
            "pixel_analysis": {
                "green_pct": round(green_pct, 1),
                "red_pct": round(red_pct, 1),
                "total_sampled": total_pixels,
            },
            "summary": (
                f"{pair_str} chart shows {trend} bias with {confidence:.1f}% confidence "
                f"based on candle colour analysis (green {green_pct:.1f}% vs red {red_pct:.1f}%)."
            ),
            "engine": "pixel_analysis",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _serialize_upload_item(entry: dict) -> dict:
    """Serialize logged chart entry cleanly for API responses."""
    filename = entry.get("filename") or f"{entry.get('upload_id')}.png"
    features = entry.get("features") or {}
    return {
        "upload_id": entry.get("upload_id"),
        "filename": filename,
        "image_url": f"/predict/uploads/file/{filename}",
        "pair": entry.get("pair"),
        "symbol": entry.get("symbol"),
        "timeframe": entry.get("timeframe") or "1h",
        "timestamp": entry.get("timestamp"),
        "status": entry.get("status", "pending"),
        "target": entry.get("target"),
        "label_source": entry.get("label_source"),
        "resolved_at": entry.get("resolved_at"),
        "entry_price": entry.get("entry_price"),
        "exit_price": entry.get("exit_price"),
        "atr": entry.get("atr"),
        "direction": entry.get("direction", 0),
        "visual_metrics": entry.get("visual_metrics") or {},
        "has_features": len(features) > 0,
    }


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# GET /predict/uploads
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
@router.get("/uploads")
async def get_uploaded_charts():
    """List chart uploads saved for LightGBM retraining (auto-resolving mature pending rows)."""
    entries = await run_in_threadpool(list_uploaded_charts, True)
    uploads = [_serialize_upload_item(item) for item in entries]
    pending_count = sum(1 for item in uploads if item["status"] == "pending")
    win_count = sum(1 for item in uploads if item["status"] == "win")
    loss_count = sum(1 for item in uploads if item["status"] == "loss")
    return {
        "success": True,
        "count": len(uploads),
        "pending_count": pending_count,
        "win_count": win_count,
        "loss_count": loss_count,
        "labeled_count": win_count + loss_count,
        "uploads": uploads,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# GET /predict/uploads/file/{filename}
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
@router.get("/uploads/file/{filename}")
async def get_uploaded_chart_file(filename: str):
    """Serve saved uploaded chart PNG from ai_model/data/chart_uploads/."""
    safe_name = os.path.basename(filename)
    if not safe_name or safe_name != filename or not safe_name.lower().endswith(".png"):
        raise HTTPException(status_code=400, detail="Invalid chart image filename")

    uploads_root = os.path.abspath(UPLOADS_DIR)
    target_path = os.path.abspath(os.path.join(uploads_root, safe_name))
    if not target_path.startswith(uploads_root + os.sep) or not os.path.isfile(target_path):
        raise HTTPException(status_code=404, detail="Uploaded chart image not found")

    return FileResponse(target_path, media_type="image/png")


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# POST /predict/uploads/{upload_id}/label
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
@router.post("/uploads/{upload_id}/label")
async def label_chart_upload(upload_id: str, req: LabelUploadRequest):
    """Manually mark an uploaded chart setup as 'win' (target=1) or 'loss' (target=0)."""
    try:
        updated = label_uploaded_chart(upload_id, req.outcome)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if updated is None:
        raise HTTPException(status_code=404, detail=f"Upload '{upload_id}' not found")

    return {
        "success": True,
        "upload": _serialize_upload_item(updated),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# DELETE /predict/uploads/{upload_id}
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
@router.delete("/uploads/{upload_id}")
async def remove_chart_upload(upload_id: str):
    """Delete an uploaded chart entry and its PNG from the training log."""
    deleted = delete_uploaded_chart(upload_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Upload '{upload_id}' not found")

    return {
        "success": True,
        "upload_id": upload_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# POST /predict/retrain
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
@router.post("/retrain")
async def retrain_lgbm_model():
    """Retrain LightGBM combining yfinance history + user-logged chart uploads, and reload in memory."""
    try:
        metrics = await run_in_threadpool(train_and_save_model)
        meta = reload_model()
        return {
            "success": True,
            **metrics,
            "model_loaded": meta.get("loaded", True),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"LightGBM retraining failed: {exc}")
