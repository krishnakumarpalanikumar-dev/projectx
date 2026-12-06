"""
mt5_bridge.py — MetaTrader 5 bridge for TradeVision AI.

Connects Python to an already-open Octa / JustMarkets MT5 terminal on Windows.
On Linux (or when the MT5 package is absent or no terminal is running) every
public function degrades gracefully in milliseconds and returns None / False.
"""

import ctypes
import logging
import sys
import threading
import time
from typing import Optional

import pandas as pd

# ── Safe MT5 import (Linux-proof) ────────────────────────────────
try:
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None

log = logging.getLogger(__name__)

# ── Symbol-name variations per broker ────────────────────────────
_SUFFIXES = ["", "m", ".pro", ".raw", ".ecn", "c", "_o"]

_ALIAS_MAP: dict[str, list[str]] = {
    "XAUUSD": ["GOLD", "XAUUSD"],
    "BTCUSDT": ["BTCUSD", "BTCUSDT"],
}

# Resolved-symbol cache  {canonical_pair: broker_symbol}
_symbol_cache: dict[str, str] = {}
_mt5_lock = threading.Lock()
_last_init_fail_mono: float = 0.0
_INIT_FAIL_COOLDOWN_SEC = 5.0

_MT5_PROCESS_NAMES = {
    "terminal64.exe",
    "terminal.exe",
    "metatrader64.exe",
    "metatrader.exe",
}

# ── Timeframe map ────────────────────────────────────────────────
MT5_TIMEFRAME_MAP: dict[str, int] = {}
if mt5 is not None:
    MT5_TIMEFRAME_MAP = {
        "1m":  mt5.TIMEFRAME_M1,
        "5m":  mt5.TIMEFRAME_M5,
        "15m": mt5.TIMEFRAME_M15,
        "30m": mt5.TIMEFRAME_M30,
        "1h":  mt5.TIMEFRAME_H1,
        "4h":  mt5.TIMEFRAME_H4,
        "1d":  mt5.TIMEFRAME_D1,
        "1w":  mt5.TIMEFRAME_W1,
        "1M":  mt5.TIMEFRAME_MN1,
    }


def _is_mt5_terminal_running() -> bool:
    """
    Fast (~5ms) check via Win32 Toolhelp32Snapshot to confirm an MT5 terminal
    process is actually open before calling mt5.initialize() (which otherwise
    attempts to spawn closed terminals or waits 60s for IPC timeout).
    """
    if sys.platform != "win32":
        return False

    try:
        import ctypes.wintypes as w

        class _PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", w.DWORD),
                ("cntUsage", w.DWORD),
                ("th32ProcessID", w.DWORD),
                ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                ("th32ModuleID", w.DWORD),
                ("cntThreads", w.DWORD),
                ("th32ParentProcessID", w.DWORD),
                ("pcPriClassBase", w.LONG),
                ("dwFlags", w.DWORD),
                ("szExeFile", w.WCHAR * 260),
            ]

        k32 = ctypes.windll.kernel32
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
        if snap == w.HANDLE(-1).value:
            return False

        try:
            pe = _PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(pe))
            while ok:
                exe = pe.szExeFile.lower()
                if exe in _MT5_PROCESS_NAMES or exe.startswith("metatrader"):
                    return True
                ok = k32.Process32NextW(snap, ctypes.byref(pe))
        finally:
            k32.CloseHandle(snap)
    except Exception:
        return False

    return False


# ── Connection ───────────────────────────────────────────────────
def ensure_mt5_connected() -> bool:
    """
    Return True only when an MT5 terminal is open/reachable AND an
    account is logged in. Calls mt5.initialize() if needed when a
    terminal process is running.
    """
    global _last_init_fail_mono

    if mt5 is None:
        return False

    if not _is_mt5_terminal_running():
        if _symbol_cache:
            _symbol_cache.clear()
        return False

    with _mt5_lock:
        try:
            if mt5.terminal_info() is None:
                now_mono = time.monotonic()
                if (now_mono - _last_init_fail_mono) < _INIT_FAIL_COOLDOWN_SEC:
                    return False
                try:
                    ok = mt5.initialize(timeout=5000)
                except TypeError:
                    ok = mt5.initialize()
                if not ok:
                    _last_init_fail_mono = now_mono

            if mt5.terminal_info() is not None and mt5.account_info() is not None:
                return True
            _last_init_fail_mono = time.monotonic()
        except Exception as exc:
            _last_init_fail_mono = time.monotonic()
            log.warning("MT5 connection check failed: %s", exc)

    return False


# ── Symbol resolver ──────────────────────────────────────────────
def resolve_mt5_symbol(pair: str) -> Optional[str]:
    """
    Map a canonical pair name (e.g. ``EURUSD``, ``XAUUSD``) to the
    broker-specific symbol that is available in the connected terminal.

    Results are cached so the lookup runs only once per pair per session.
    Returns ``None`` when MT5 is unavailable or no variant matches.
    """
    if mt5 is None:
        return None

    pair_upper = pair.upper()

    # Return from cache if already resolved
    if pair_upper in _symbol_cache:
        return _symbol_cache[pair_upper]

    # Build a list of base names to try
    base_names = _ALIAS_MAP.get(pair_upper, [pair_upper])

    with _mt5_lock:
        if pair_upper in _symbol_cache:
            return _symbol_cache[pair_upper]

        for base in base_names:
            for suffix in _SUFFIXES:
                candidate = f"{base}{suffix}"
                try:
                    info = mt5.symbol_info(candidate)
                    if info is not None:
                        mt5.symbol_select(candidate, True)
                        _symbol_cache[pair_upper] = candidate
                        log.info("Resolved %s -> %s", pair_upper, candidate)
                        return candidate
                except Exception:
                    continue

    log.warning("Could not resolve MT5 symbol for %s", pair_upper)
    return None


# ── Live tick price ──────────────────────────────────────────────
def get_mt5_price(pair: str) -> Optional[dict]:
    """
    Fetch the latest tick for *pair* from the MT5 terminal.

    Returns ``{"price", "bid", "ask", "spread", "broker_symbol"}`` or ``None``.
    """
    if not ensure_mt5_connected():
        return None

    broker_sym = resolve_mt5_symbol(pair)
    if broker_sym is None:
        return None

    try:
        with _mt5_lock:
            tick = mt5.symbol_info_tick(broker_sym)
        if tick is None:
            return None

        price = tick.last if tick.last > 0 else (tick.bid + tick.ask) / 2.0
        spread = round(max(0.0, float(tick.ask - tick.bid)), 6)
        return {
            "price": float(price),
            "bid": float(tick.bid),
            "ask": float(tick.ask),
            "spread": spread,
            "broker_symbol": broker_sym,
        }
    except Exception as exc:
        log.error("get_mt5_price(%s) failed: %s", pair, exc)
        return None


# ── Historical OHLC bars ────────────────────────────────────────
def get_mt5_ohlc(
    pair: str,
    interval: str = "1h",
    count: int = 500,
) -> Optional[pd.DataFrame]:
    """
    Fetch *count* historical OHLC bars for *pair* at *interval* from the
    MT5 terminal.

    Returns a DataFrame with columns
    ``["datetime", "open", "high", "low", "close", "volume"]``
    sorted ascending (oldest first), or ``None`` on failure.
    """
    if not ensure_mt5_connected():
        return None

    broker_sym = resolve_mt5_symbol(pair)
    if broker_sym is None:
        return None

    tf_const = MT5_TIMEFRAME_MAP.get(interval)
    if tf_const is None:
        log.warning("Unsupported MT5 interval: %s", interval)
        return None

    try:
        with _mt5_lock:
            rates = mt5.copy_rates_from_pos(broker_sym, tf_const, 0, count)
        if rates is None or len(rates) == 0:
            return None

        df = pd.DataFrame(rates)

        # Convert Unix epoch -> timezone-aware UTC datetime
        df["datetime"] = pd.to_datetime(df["time"], unit="s", utc=True)

        # Rename tick_volume -> volume
        if "tick_volume" in df.columns:
            df.rename(columns={"tick_volume": "volume"}, inplace=True)

        # Keep only the columns the rest of the app expects
        cols = ["datetime", "open", "high", "low", "close", "volume"]
        df = df[[c for c in cols if c in df.columns]]

        # Sort ascending (oldest -> newest)
        df.sort_values("datetime", inplace=True)
        df.reset_index(drop=True, inplace=True)

        return df
    except Exception as exc:
        log.error("get_mt5_ohlc(%s, %s, %d) failed: %s", pair, interval, count, exc)
        return None
