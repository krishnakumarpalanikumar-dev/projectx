"""
TradeVision AI — Automated Live Shadow Paper-Trade Tracker
==========================================================
Persists actionable `mt5_live` predictions from POST /predict/analyze into
SQLite (`ai_model/data/shadow_trades.sqlite`) with deduplication by
`(pair, timeframe, bar_open_utc, mode)`, and conservatively resolves OPEN
trades (SL-before-TP, spread-aware) against subsequent MT5 candles.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

import numpy as np
import pandas as pd

from mt5_bridge import ensure_mt5_connected, get_mt5_ohlc

log = logging.getLogger("shadow_tracker")

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
DB_PATH = os.path.join(DATA_DIR, "shadow_trades.sqlite")
VALID_MODES = ("vision", "scanner", "auto_scanner", "auto_overlap", "shadow_v3", "shadow_v4")
_DB_LOCK = threading.Lock()


def is_holiday_period_utc(ts_iso: str) -> bool:
    """Return True strictly for 2026-12-21 through 2027-01-02 UTC (low-liquidity holiday window)."""
    dt = pd.to_datetime(ts_iso, utc=True, errors="coerce")
    if pd.isna(dt):
        return False
    d = dt.date()
    return datetime(2026, 12, 21).date() <= d <= datetime(2027, 1, 2).date()

HORIZON_BY_TF: Dict[str, int] = {
    "1m": 48,
    "5m": 48,
    "15m": 36,
    "30m": 36,
    "1h": 36,
    "4h": 36,
    "1d": 36,
}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS shadow_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp_utc TEXT NOT NULL,
    bar_open_utc TEXT NOT NULL,
    pair TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    model_key TEXT,
    signal TEXT NOT NULL,
    setup_grade TEXT,
    prob_buy REAL,
    prob_sell REAL,
    entry_price REAL NOT NULL,
    stop_loss REAL NOT NULL,
    take_profit REAL NOT NULL,
    atr REAL,
    mt5_spread REAL,
    ist_session TEXT,
    h1_bias TEXT,
    sr_warning TEXT,
    data_source TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN',
    exit_price REAL,
    exit_time_utc TEXT,
    r_outcome REAL,
    mode TEXT NOT NULL,
    cleared_threshold INTEGER NOT NULL DEFAULT 1,
    is_holiday_period INTEGER NOT NULL DEFAULT 0,
    UNIQUE(pair, timeframe, bar_open_utc, mode)
);
"""


def _connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    target = db_path or DB_PATH
    os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    conn = sqlite3.connect(target, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute(_SCHEMA_SQL)
    # Safe idempotent migration for pre-Phase-5 SQLite DBs
    cols = {r[1] for r in conn.execute("PRAGMA table_info(shadow_trades)").fetchall()}
    if "cleared_threshold" not in cols:
        conn.execute("ALTER TABLE shadow_trades ADD COLUMN cleared_threshold INTEGER NOT NULL DEFAULT 1")
    if "is_holiday_period" not in cols:
        conn.execute("ALTER TABLE shadow_trades ADD COLUMN is_holiday_period INTEGER NOT NULL DEFAULT 0")
    conn.commit()
    return conn


def log_shadow_trade(
    *,
    bar_open_utc: str,
    pair: str,
    timeframe: str,
    model_key: Optional[str],
    signal: str,
    setup_grade: Optional[str],
    prob_buy: Optional[float],
    prob_sell: Optional[float],
    entry_price: Optional[float],
    stop_loss: Optional[float],
    take_profit: Optional[float],
    atr: Optional[float],
    mt5_spread: Optional[float],
    ist_session: Optional[str],
    h1_bias: Optional[str],
    sr_warning: Optional[str],
    data_source: str,
    mode: str,
    cleared_threshold: bool = True,
    is_holiday_period: Optional[bool] = None,
    db_path: Optional[str] = None,
) -> bool:
    """
    Record an actionable `mt5_live` paper trade. Returns True if newly inserted,
    False if skipped (non-mt5_live, HOLD, missing levels, or duplicate key).
    """
    sig_u = str(signal or "").upper()
    if data_source != "mt5_live":
        return False
    if sig_u == "HOLD" or ("BUY" not in sig_u and "SELL" not in sig_u):
        return False
    if entry_price is None or stop_loss is None or take_profit is None:
        return False
    if not bar_open_utc:
        return False

    norm_mode = str(mode or "scanner").lower().strip()
    if norm_mode not in VALID_MODES:
        norm_mode = "scanner"
    bar_dt = pd.to_datetime(bar_open_utc, utc=True, errors="coerce")
    if pd.isna(bar_dt):
        return False
    bar_key = bar_dt.isoformat()
    now_iso = datetime.now(timezone.utc).isoformat()
    holiday_flag = int(is_holiday_period_utc(bar_key) if is_holiday_period is None else bool(is_holiday_period))
    cleared_flag = int(bool(cleared_threshold))

    with _DB_LOCK:
        conn = _connect(db_path)
        try:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO shadow_trades (
                    timestamp_utc, bar_open_utc, pair, timeframe, model_key,
                    signal, setup_grade, prob_buy, prob_sell,
                    entry_price, stop_loss, take_profit, atr, mt5_spread,
                    ist_session, h1_bias, sr_warning, data_source,
                    status, exit_price, exit_time_utc, r_outcome, mode,
                    cleared_threshold, is_holiday_period
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', NULL, NULL, NULL, ?, ?, ?)
                """,
                (
                    now_iso,
                    bar_key,
                    str(pair).upper(),
                    str(timeframe).lower(),
                    model_key,
                    sig_u,
                    setup_grade,
                    float(prob_buy) if prob_buy is not None else None,
                    float(prob_sell) if prob_sell is not None else None,
                    float(entry_price),
                    float(stop_loss),
                    float(take_profit),
                    float(atr) if atr is not None else None,
                    float(mt5_spread) if mt5_spread is not None else None,
                    ist_session,
                    h1_bias,
                    sr_warning,
                    data_source,
                    norm_mode,
                    cleared_flag,
                    holiday_flag,
                ),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()


def resolve_open_shadow_trades(
    *,
    db_path: Optional[str] = None,
    ohlc_provider: Optional[Callable[[str, str, int], Optional[pd.DataFrame]]] = None,
) -> Dict[str, int]:
    """
    Resolve OPEN shadow trades conservatively against subsequent MT5 bars:
      - BUY: SL/TP checked against Bid low/high; same-bar dual hit -> LOSS (-1.0R).
      - SELL: SL/TP checked against Ask (high+spread / low+spread); dual hit -> LOSS (-1.0R).
      - TIMEOUT after `horizon` bars (`48` for 5m, `36` for 15m/1h): net mark-to-market R.
    """
    if ohlc_provider is None and not ensure_mt5_connected():
        with _DB_LOCK:
            conn = _connect(db_path)
            try:
                open_cnt = int(conn.execute("SELECT COUNT(*) FROM shadow_trades WHERE status='OPEN'").fetchone()[0])
            finally:
                conn.close()
        return {"checked": 0, "resolved": 0, "wins": 0, "losses": 0, "timeouts": 0, "still_open": open_cnt}

    fetch_fn = ohlc_provider or (lambda pair, tf, count: get_mt5_ohlc(pair, interval=tf, count=count))

    with _DB_LOCK:
        conn = _connect(db_path)
        try:
            open_rows = [dict(r) for r in conn.execute("SELECT * FROM shadow_trades WHERE status='OPEN' ORDER BY id ASC").fetchall()]
        finally:
            conn.close()

    if not open_rows:
        return {"checked": 0, "resolved": 0, "wins": 0, "losses": 0, "timeouts": 0, "still_open": 0}

    bars_cache: Dict[tuple, Optional[pd.DataFrame]] = {}
    updates: List[tuple] = []
    wins = losses = timeouts = 0

    for row in open_rows:
        pair = row["pair"]
        tf = row["timeframe"]
        key = (pair, tf)
        if key not in bars_cache:
            try:
                df = fetch_fn(pair, tf, 500)
                if df is not None and not df.empty:
                    df = df.copy()
                    df["datetime"] = pd.to_datetime(df["datetime"], utc=True)
                    df = df.sort_values("datetime").reset_index(drop=True)
                bars_cache[key] = df
            except Exception as exc:
                log.warning("Failed fetching bars for shadow resolve %s %s: %s", pair, tf, exc)
                bars_cache[key] = None

        df = bars_cache[key]
        if df is None or df.empty:
            continue

        bar_open_dt = pd.to_datetime(row["bar_open_utc"], utc=True)
        future = df[df["datetime"] > bar_open_dt]
        if future.empty:
            continue

        horizon = HORIZON_BY_TF.get(tf, 36)
        sig = str(row["signal"]).upper()
        is_buy = "BUY" in sig
        entry = float(row["entry_price"])
        sl = float(row["stop_loss"])
        tp = float(row["take_profit"])
        risk = abs(entry - sl)
        if risk <= 0:
            continue
        sp = float(row["mt5_spread"] or 0.0)

        sub = future.iloc[:horizon]
        new_status = None
        exit_px = None
        exit_dt = None
        r_out = None

        for bar in sub.itertuples(index=False):
            hi = float(bar.high)
            lo = float(bar.low)
            bdt = pd.to_datetime(bar.datetime, utc=True).isoformat()
            if is_buy:
                # Conservative SL-before-TP on Bid prices
                if lo <= sl:
                    new_status, exit_px, exit_dt, r_out = "LOSS", sl, bdt, -1.0
                    break
                if hi >= tp:
                    new_status, exit_px, exit_dt, r_out = "WIN", tp, bdt, round(abs(tp - entry) / risk, 4)
                    break
            else:
                # Conservative SL-before-TP on Ask prices (high/low + spread)
                if hi + sp >= sl:
                    new_status, exit_px, exit_dt, r_out = "LOSS", sl, bdt, -1.0
                    break
                if lo + sp <= tp:
                    new_status, exit_px, exit_dt, r_out = "WIN", tp, bdt, round(abs(entry - tp) / risk, 4)
                    break

        if new_status is None and len(future) >= horizon:
            end_bar = sub.iloc[-1]
            exit_dt = pd.to_datetime(end_bar["datetime"], utc=True).isoformat()
            if is_buy:
                exit_px = float(end_bar["close"])
                r_out = round((exit_px - entry) / risk, 4)
            else:
                exit_px = float(end_bar["close"]) + sp
                r_out = round((entry - exit_px) / risk, 4)
            new_status = "TIMEOUT"

        if new_status is not None:
            updates.append((new_status, exit_px, exit_dt, r_out, int(row["id"])))
            if new_status == "WIN":
                wins += 1
            elif new_status == "LOSS":
                losses += 1
            else:
                timeouts += 1

    if updates:
        with _DB_LOCK:
            conn = _connect(db_path)
            try:
                conn.executemany(
                    "UPDATE shadow_trades SET status=?, exit_price=?, exit_time_utc=?, r_outcome=? WHERE id=?",
                    updates,
                )
                conn.commit()
            finally:
                conn.close()

    return {
        "checked": len(open_rows),
        "resolved": len(updates),
        "wins": wins,
        "losses": losses,
        "timeouts": timeouts,
        "still_open": len(open_rows) - len(updates),
    }


def _compute_bucket_stats(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(rows)
    open_cnt = sum(1 for r in rows if r["status"] == "OPEN")
    closed = [r for r in rows if r["status"] in ("WIN", "LOSS", "TIMEOUT") and r["r_outcome"] is not None]
    wins = sum(1 for r in closed if r["status"] == "WIN")
    losses = sum(1 for r in closed if r["status"] == "LOSS")
    timeouts = sum(1 for r in closed if r["status"] == "TIMEOUT")

    if not closed:
        return {
            "total": total,
            "open": open_cnt,
            "closed": 0,
            "wins": 0,
            "losses": 0,
            "timeouts": 0,
            "win_rate_pct": 0.0,
            "avg_r": 0.0,
            "total_r": 0.0,
            "profit_factor": 0.0,
            "max_dd_r": 0.0,
        }

    closed_sorted = sorted(closed, key=lambda r: r.get("exit_time_utc") or r.get("timestamp_utc") or "")
    rs = np.array([float(r["r_outcome"]) for r in closed_sorted], dtype=float)
    gross_win = float(rs[rs > 0].sum())
    gross_loss = float(abs(rs[rs < 0].sum()))
    pf = gross_win / gross_loss if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    cum = np.cumsum(rs)
    peak = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]
    max_dd = float((peak - cum).max())

    return {
        "total": total,
        "open": open_cnt,
        "closed": len(closed),
        "wins": wins,
        "losses": losses,
        "timeouts": timeouts,
        "win_rate_pct": round(wins / len(closed) * 100.0, 2),
        "avg_r": round(float(rs.mean()), 4),
        "total_r": round(float(rs.sum()), 2),
        "profit_factor": round(float(pf), 3),
        "max_dd_r": round(max_dd, 2),
    }


def get_shadow_summary(
    *,
    auto_resolve: bool = True,
    exclude_holiday: bool = False,
    db_path: Optional[str] = None,
    poller_status: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Optionally resolve OPEN trades when MT5 is connected, then return forward stats."""
    resolve_info = None
    if auto_resolve and ensure_mt5_connected():
        try:
            resolve_info = resolve_open_shadow_trades(db_path=db_path)
        except Exception as exc:
            log.warning("Shadow auto-resolve warning: %s", exc)

    with _DB_LOCK:
        conn = _connect(db_path)
        try:
            all_rows = [dict(r) for r in conn.execute("SELECT * FROM shadow_trades ORDER BY timestamp_utc DESC").fetchall()]
        finally:
            conn.close()

    total_unfiltered = len(all_rows)
    if exclude_holiday:
        rows = [r for r in all_rows if int(r.get("is_holiday_period") or 0) == 0]
    else:
        rows = all_rows
    holiday_excluded_count = total_unfiltered - len(rows)

    by_mode: Dict[str, Any] = {}
    for m in VALID_MODES:
        by_mode[m] = _compute_bucket_stats([r for r in rows if r["mode"] == m])

    by_pair_tf: Dict[str, Any] = {}
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        k = f"{r['pair']}_{r['timeframe']}"
        groups.setdefault(k, []).append(r)
    for k, grp in sorted(groups.items()):
        by_pair_tf[k] = _compute_bucket_stats(grp)

    return {
        "success": True,
        "db_path": db_path or DB_PATH,
        "exclude_holiday": bool(exclude_holiday),
        "total_unfiltered": total_unfiltered,
        "holiday_excluded_count": holiday_excluded_count,
        "poller_status": poller_status,
        "auto_resolved": resolve_info,
        "overall": _compute_bucket_stats(rows),
        "by_mode": by_mode,
        "by_pair_timeframe": by_pair_tf,
        "recent_trades": rows[:30],
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
