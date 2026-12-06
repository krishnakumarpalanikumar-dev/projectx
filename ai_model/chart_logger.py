"""
TradeVision AI — Chart Upload Training Log
===========================================
Persists uploaded chart screenshots and snapshots live yfinance technical
features so future LightGBM retraining runs incorporate user-labeled and
auto-resolved setups with higher sample weight.
"""

import io
import os
import json
import uuid
import logging
import threading
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List, Tuple

import pandas as pd

from data_collector import (
    SUPPORTED_PAIRS,
    PAIR_DISPLAY_SYMBOLS,
    get_ohlc_history,
    get_current_price,
    normalize_timeframe,
    calculate_atr,
)
from indicators import FEATURE_COLUMNS, compute_indicators_df

logger = logging.getLogger("chart_logger")

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
UPLOADS_DIR = os.path.join(DATA_DIR, "chart_uploads")
LOG_PATH = os.path.join(DATA_DIR, "chart_upload_log.json")

_LOG_LOCK = threading.Lock()

TIMEFRAME_SECONDS: Dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
    "1wk": 604800,
    "1mo": 2592000,
}


def _ensure_storage() -> None:
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    if not os.path.exists(LOG_PATH):
        with open(LOG_PATH, "w", encoding="utf-8") as f:
            json.dump([], f)


def _read_log_unlocked() -> List[Dict[str, Any]]:
    _ensure_storage()
    try:
        with open(LOG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning(f"Failed to read chart upload log cleanly: {exc}")
        return []


def _write_log_unlocked(entries: List[Dict[str, Any]]) -> None:
    _ensure_storage()
    tmp_path = f"{LOG_PATH}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(entries, f, indent=2)
    os.replace(tmp_path, LOG_PATH)


def _save_png(image_bytes: bytes, dest_path: str) -> None:
    """Persist uploaded image bytes cleanly as PNG."""
    _ensure_storage()
    try:
        from PIL import Image

        with Image.open(io.BytesIO(image_bytes)) as img:
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGB")
            img.save(dest_path, format="PNG")
            return
    except Exception:
        pass

    with open(dest_path, "wb") as f:
        f.write(image_bytes)


def log_uploaded_chart(
    image_bytes: bytes,
    pair: Optional[str],
    timeframe: str,
    visual_metrics: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Save uploaded chart PNG and snapshot live technical features for ML retraining."""
    visual_metrics = dict(visual_metrics or {})
    norm_pair = pair.strip().upper() if pair and isinstance(pair, str) else None
    if norm_pair and norm_pair not in SUPPORTED_PAIRS:
        norm_pair = None

    norm_tf = normalize_timeframe(timeframe or "1h") or "1h"

    upload_id = f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
    filename = f"{upload_id}.png"
    dest_path = os.path.join(UPLOADS_DIR, filename)
    _save_png(image_bytes, dest_path)

    features: Dict[str, float] = {}
    entry_price: Optional[float] = None
    atr_val: Optional[float] = None

    visual_trend = str(visual_metrics.get("trend", "sideways")).lower()
    direction = 1 if visual_trend == "bullish" else (-1 if visual_trend == "bearish" else 0)

    if norm_pair:
        try:
            ohlc_df = get_ohlc_history(norm_pair, interval=norm_tf, outputsize=200)
            if ohlc_df is not None and not ohlc_df.empty:
                enriched = compute_indicators_df(ohlc_df)
                if not enriched.empty:
                    last = enriched.iloc[-1]
                    features = {col: float(last[col]) for col in FEATURE_COLUMNS}
                    close_val = float(last["close"])
                    ema_20 = float(last["ema_20"])
                    macd = float(last["macd"])
                    macd_sig = float(last["macd_signal"])

                    live_px = get_current_price(norm_pair)
                    entry_price = round(float(live_px if live_px is not None else close_val), 6)

                    raw_atr = float(last.get("atr", 0.0) or 0.0)
                    if raw_atr <= 0:
                        tail_records = ohlc_df.tail(50).to_dict(orient="records")
                        raw_atr = calculate_atr(tail_records, period=14)
                    atr_val = float(raw_atr) if raw_atr > 0 else None

                    if close_val > ema_20 and macd > macd_sig:
                        direction = 1
                    elif close_val < ema_20 and macd < macd_sig:
                        direction = -1
        except Exception as exc:
            logger.warning(f"Snapshot feature extraction failed for {norm_pair}: {exc}")

    entry: Dict[str, Any] = {
        "upload_id": upload_id,
        "filename": filename,
        "pair": norm_pair,
        "symbol": PAIR_DISPLAY_SYMBOLS.get(norm_pair, norm_pair) if norm_pair else None,
        "timeframe": norm_tf,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "status": "pending",
        "target": None,
        "label_source": None,
        "resolved_at": None,
        "entry_price": entry_price,
        "exit_price": None,
        "atr": round(atr_val, 6) if atr_val is not None else None,
        "direction": direction,
        "visual_metrics": visual_metrics,
        "features": features,
    }

    with _LOG_LOCK:
        entries = _read_log_unlocked()
        entries.append(entry)
        _write_log_unlocked(entries)

    logger.info(
        f"Logged uploaded chart {upload_id} | pair={norm_pair} tf={norm_tf} "
        f"direction={direction} features_captured={len(features) == len(FEATURE_COLUMNS)}"
    )
    return entry


def auto_resolve_pending_charts() -> int:
    """Resolve pending charts older than 1 candle against newer yfinance bars (1:2 R:R ATR barriers)."""
    now_utc = datetime.now(timezone.utc)

    with _LOG_LOCK:
        entries = _read_log_unlocked()

    candidates: List[Tuple[int, Dict[str, Any]]] = []
    for idx, entry in enumerate(entries):
        if entry.get("status") != "pending":
            continue
        pair = entry.get("pair")
        tf = entry.get("timeframe") or "1h"
        entry_price = entry.get("entry_price")
        atr_val = entry.get("atr")
        direction = entry.get("direction")

        if (
            not pair
            or pair not in SUPPORTED_PAIRS
            or entry_price is None
            or atr_val is None
            or float(atr_val) <= 0
            or direction not in (1, -1)
        ):
            continue

        try:
            upload_dt = pd.to_datetime(entry.get("timestamp"), utc=True)
        except Exception:
            continue

        bar_secs = TIMEFRAME_SECONDS.get(tf, 3600)
        if (now_utc - upload_dt).total_seconds() < bar_secs:
            continue

        candidates.append((idx, entry))

    if not candidates:
        return 0

    resolved_updates: Dict[str, Dict[str, Any]] = {}
    for _, entry in candidates:
        pair = entry["pair"]
        tf = entry.get("timeframe") or "1h"
        upload_id = entry["upload_id"]
        entry_price = float(entry["entry_price"])
        atr_val = float(entry["atr"])
        direction = int(entry["direction"])

        try:
            upload_dt = pd.to_datetime(entry["timestamp"], utc=True)
            df = get_ohlc_history(pair, interval=tf, outputsize=200)
            if df is None or df.empty:
                continue

            newer = df[pd.to_datetime(df["datetime"], utc=True) > upload_dt]
            if newer.empty:
                continue

            sl = entry_price - (1.5 * atr_val) if direction == 1 else entry_price + (1.5 * atr_val)
            tp = entry_price + (3.0 * atr_val) if direction == 1 else entry_price - (3.0 * atr_val)

            target: Optional[int] = None
            status: Optional[str] = None
            exit_price: Optional[float] = None

            for _, bar in newer.iterrows():
                high = float(bar["high"])
                low = float(bar["low"])
                if direction == 1:
                    if low <= sl and high >= tp:
                        target, status, exit_price = 0, "loss", round(sl, 6)
                        break
                    if low <= sl:
                        target, status, exit_price = 0, "loss", round(sl, 6)
                        break
                    if high >= tp:
                        target, status, exit_price = 1, "win", round(tp, 6)
                        break
                else:
                    if high >= sl and low <= tp:
                        target, status, exit_price = 0, "loss", round(sl, 6)
                        break
                    if high >= sl:
                        target, status, exit_price = 0, "loss", round(sl, 6)
                        break
                    if low <= tp:
                        target, status, exit_price = 1, "win", round(tp, 6)
                        break

            if target is not None and status is not None:
                resolved_updates[upload_id] = {
                    "status": status,
                    "target": target,
                    "exit_price": exit_price,
                    "label_source": "auto",
                    "resolved_at": datetime.now(timezone.utc).isoformat(),
                }
        except Exception as exc:
            logger.warning(f"Auto-resolution check failed for upload {upload_id}: {exc}")

    if not resolved_updates:
        return 0

    resolved_count = 0
    with _LOG_LOCK:
        current_entries = _read_log_unlocked()
        for entry in current_entries:
            uid = entry.get("upload_id")
            if uid in resolved_updates and entry.get("status") == "pending":
                entry.update(resolved_updates[uid])
                resolved_count += 1
        if resolved_count > 0:
            _write_log_unlocked(current_entries)

    logger.info(f"Auto-resolved {resolved_count} pending chart uploads")
    return resolved_count


def label_uploaded_chart(upload_id: str, outcome: str) -> Optional[Dict[str, Any]]:
    """Manually label a logged chart upload as 'win' (target=1) or 'loss' (target=0)."""
    norm_outcome = str(outcome or "").strip().lower()
    if norm_outcome not in ("win", "loss"):
        raise ValueError("Outcome must be 'win' or 'loss'")

    target_val = 1 if norm_outcome == "win" else 0

    with _LOG_LOCK:
        entries = _read_log_unlocked()
        updated_entry: Optional[Dict[str, Any]] = None
        for entry in entries:
            if entry.get("upload_id") == upload_id:
                entry["status"] = norm_outcome
                entry["target"] = target_val
                entry["label_source"] = "manual"
                entry["resolved_at"] = datetime.now(timezone.utc).isoformat()
                updated_entry = dict(entry)
                break

        if updated_entry is None:
            return None

        _write_log_unlocked(entries)
        return updated_entry


def delete_uploaded_chart(upload_id: str) -> bool:
    """Remove an uploaded chart entry from the training log and delete its PNG."""
    removed_filename: Optional[str] = None

    with _LOG_LOCK:
        entries = _read_log_unlocked()
        kept: List[Dict[str, Any]] = []
        for entry in entries:
            if entry.get("upload_id") == upload_id:
                removed_filename = entry.get("filename") or f"{upload_id}.png"
            else:
                kept.append(entry)

        if len(kept) == len(entries):
            return False

        _write_log_unlocked(kept)

    if removed_filename:
        safe_name = os.path.basename(removed_filename)
        img_path = os.path.join(UPLOADS_DIR, safe_name)
        if os.path.exists(img_path):
            try:
                os.remove(img_path)
            except OSError as exc:
                logger.warning(f"Unable to remove image file {img_path}: {exc}")

    return True


def list_uploaded_charts(auto_resolve: bool = True) -> List[Dict[str, Any]]:
    """Return logged chart uploads newest-first, optionally auto-resolving eligible pending items."""
    if auto_resolve:
        try:
            auto_resolve_pending_charts()
        except Exception as exc:
            logger.warning(f"Auto-resolve skipped in list_uploaded_charts: {exc}")

    with _LOG_LOCK:
        entries = _read_log_unlocked()

    return sorted(entries, key=lambda item: item.get("timestamp", ""), reverse=True)


def get_labeled_training_rows() -> Tuple[pd.DataFrame, pd.Series]:
    """Return labeled (target in {0, 1}) feature rows and target labels for LightGBM training."""
    with _LOG_LOCK:
        entries = _read_log_unlocked()

    feature_rows: List[Dict[str, float]] = []
    targets: List[int] = []

    for entry in entries:
        target = entry.get("target")
        features = entry.get("features")
        if target not in (0, 1) or not isinstance(features, dict):
            continue
        if not all(col in features for col in FEATURE_COLUMNS):
            continue

        try:
            clean_row = {col: float(features[col]) for col in FEATURE_COLUMNS}
            feature_rows.append(clean_row)
            targets.append(int(target))
        except (TypeError, ValueError):
            continue

    if not feature_rows:
        return pd.DataFrame(columns=FEATURE_COLUMNS), pd.Series(dtype=int)

    X_logged = pd.DataFrame(feature_rows, columns=FEATURE_COLUMNS).astype(float)
    y_logged = pd.Series(targets, dtype=int)
    return X_logged, y_logged
