"""
TradeVision AI — Health Check Routes
=====================================
"""

import os
import sys
from datetime import datetime, timezone

from fastapi import APIRouter
from starlette.concurrency import run_in_threadpool

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "ai_model"))
from ml_model import get_model_metadata
from mt5_bridge import ensure_mt5_connected

router = APIRouter()


@router.get("/")
async def root():
    """Root endpoint — confirms the server is running."""
    model_meta = get_model_metadata()
    return {
        "status": "running",
        "service": "TradeVision AI",
        "engine": "lightgbm_yfinance",
        "model_loaded": model_meta.get("loaded", False),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/health")
async def health():
    """Detailed health check — probes live MT5 terminal so late launches auto-connect."""
    model_meta = get_model_metadata()
    mt5_connected = bool(await run_in_threadpool(ensure_mt5_connected))
    return {
        "status": "healthy",
        "services": {
            "market_data": "mt5_live" if mt5_connected else "yfinance",
            "mt5_connected": mt5_connected,
            "ml_engine": "lightgbm_model",
            "model_loaded": model_meta.get("loaded", False),
            "artifact_exists": model_meta.get("artifact_exists", False),
            "image_analysis": "pixel_analysis",
        },
        "model_metrics": {
            "val_accuracy": model_meta.get("val_accuracy"),
            "val_roc_auc": model_meta.get("val_roc_auc"),
            "sample_count": model_meta.get("sample_count"),
            "historical_samples": model_meta.get("historical_samples"),
            "logged_chart_samples": model_meta.get("logged_chart_samples"),
            "trained_at": model_meta.get("trained_at"),
        },
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
