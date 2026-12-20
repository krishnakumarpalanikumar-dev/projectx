"""
TradeVision AI — Shadow Paper-Trade Routes
===========================================
Forward-tracks actionable `mt5_live` predictions stored in SQLite without
placing real or demo orders in MetaTrader 5.
"""

import os
import sys
from datetime import datetime, timezone

from fastapi import APIRouter, Query
from starlette.concurrency import run_in_threadpool

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "ai_model"))
from shadow_tracker import get_shadow_summary, resolve_open_shadow_trades
from shadow_poller import get_poller_status

router = APIRouter()


@router.post("/resolve")
async def shadow_resolve():
    """Evaluate all OPEN shadow trades conservatively against subsequent MT5 bars."""
    result = await run_in_threadpool(resolve_open_shadow_trades)
    return {
        "success": True,
        **result,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/summary")
async def shadow_summary(exclude_holiday: bool = Query(False)):
    """Safely resolve OPEN shadow trades if MT5 is connected, then return summary stats."""
    return await run_in_threadpool(
        get_shadow_summary,
        auto_resolve=True,
        exclude_holiday=exclude_holiday,
        poller_status=get_poller_status(),
    )
