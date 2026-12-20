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
    "XAUUSD": ["XAUUSD", "GOLD"],
    "BTCUSDT": ["BTCUSD", "BTCUSDT"],
}

# Resolved-symbol cache  {canonical_pair: broker_symbol}
_symbol_cache: dict[str, str] = {}
_mt5_lock = threading.Lock()
_last_init_fail_mono: float = 0.0
_connected_path: Optional[str] = None
_connect_epoch: int = 0
_was_connected: bool = False
_INIT_FAIL_COOLDOWN_SEC = 3.0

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


def _find_running_mt5_paths() -> list[str]:
    """
    Fast (~8ms) check via Win32 Toolhelp32Snapshot + QueryFullProcessImageNameW
    to list all currently running MT5 terminal executable paths.
    Prioritizes Program Files / non-AppData installations ahead of AppData ghost copies.
    """
    if sys.platform != "win32":
        return []

    paths: list[str] = []
    seen_lower: set[str] = set()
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
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
        if snap == w.HANDLE(-1).value:
            return []

        try:
            pe = _PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(pe))
            while ok:
                exe = pe.szExeFile.lower()
                if exe in _MT5_PROCESS_NAMES or exe.startswith("metatrader"):
                    h_proc = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pe.th32ProcessID)
                    full_path = ""
                    if h_proc:
                        try:
                            buf = ctypes.create_unicode_buffer(520)
                            size = w.DWORD(520)
                            if k32.QueryFullProcessImageNameW(h_proc, 0, buf, ctypes.byref(size)):
                                full_path = buf.value
                        finally:
                            k32.CloseHandle(h_proc)
                    key = (full_path or exe).lower()
                    if key not in seen_lower:
                        seen_lower.add(key)
                        paths.append(full_path)
                ok = k32.Process32NextW(snap, ctypes.byref(pe))
        finally:
            k32.CloseHandle(snap)
    except Exception:
        return []

    # Sort so Program Files installs precede AppData ghost copies (and known working path first)
    def _sort_key(p: str) -> tuple[int, int, str]:
        pl = (p or "").lower()
        is_cached = 0 if (_connected_path and pl == _connected_path.lower()) else 1
        is_appdata = 1 if "\\appdata\\" in pl else 0
        return (is_cached, is_appdata, pl)

    paths.sort(key=_sort_key)
    return paths


def _is_mt5_terminal_running() -> bool:
    """Return True if at least one MT5 terminal executable is currently running."""
    return len(_find_running_mt5_paths()) > 0


def get_mt5_connect_epoch() -> int:
    """Return monotonically increasing counter incremented on each fresh MT5 connection."""
    return _connect_epoch


# ── Connection ───────────────────────────────────────────────────
def ensure_mt5_connected() -> bool:
    """
    Return True only when an MT5 terminal is open/reachable AND an
    account is logged in. Automatically reconnects (throttled to max
    once every 3 seconds on failures) when MT5 opens after Uvicorn.
    """
    global _last_init_fail_mono, _connected_path, _connect_epoch, _was_connected

    if mt5 is None:
        return False

    running_paths = _find_running_mt5_paths()
    if not running_paths:
        with _mt5_lock:
            if _symbol_cache:
                _symbol_cache.clear()
            _connected_path = None
            _last_init_fail_mono = 0.0
            if _was_connected:
                _was_connected = False
                try:
                    mt5.shutdown()
                except Exception:
                    pass
        return False

    with _mt5_lock:
        try:
            ti = mt5.terminal_info()
            ai = mt5.account_info()
            if ti is not None and bool(getattr(ti, "connected", True)) and ai is not None:
                _was_connected = True
                return True

            now_mono = time.monotonic()
            if (now_mono - _last_init_fail_mono) < _INIT_FAIL_COOLDOWN_SEC:
                return False

            # Close stale IPC handle before fresh initialize attempt against live terminal64.exe
            if _was_connected or ti is not None:
                _was_connected = False
                try:
                    mt5.shutdown()
                except Exception:
                    pass

            _symbol_cache.clear()
            candidates = [p for p in running_paths if p] or [""]
            for exe_path in candidates:
                try:
                    if exe_path:
                        try:
                            ok = mt5.initialize(path=exe_path, timeout=4000)
                        except TypeError:
                            ok = mt5.initialize(path=exe_path)
                    else:
                        try:
                            ok = mt5.initialize(timeout=4000)
                        except TypeError:
                            ok = mt5.initialize()

                    ti_new = mt5.terminal_info() if ok else None
                    ai_new = mt5.account_info() if ok else None
                    if ok and ti_new is not None and bool(getattr(ti_new, "connected", True)) and ai_new is not None:
                        if exe_path:
                            _connected_path = exe_path
                        _last_init_fail_mono = 0.0
                        _was_connected = True
                        _connect_epoch += 1
                        log.info("MT5 connected dynamically (login=%s, server=%s, epoch=%d)", ai_new.login, ai_new.server, _connect_epoch)
                        return True
                    mt5.shutdown()
                except Exception:
                    continue

            # Fallback default initialize if explicit path attempts failed
            try:
                ok = mt5.initialize(timeout=4000)
            except TypeError:
                ok = mt5.initialize()
            ti_fb = mt5.terminal_info() if ok else None
            ai_fb = mt5.account_info() if ok else None
            if ok and ti_fb is not None and bool(getattr(ti_fb, "connected", True)) and ai_fb is not None:
                _last_init_fail_mono = 0.0
                _was_connected = True
                _connect_epoch += 1
                log.info("MT5 connected via default initialize (login=%s, epoch=%d)", ai_fb.login, _connect_epoch)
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
                        tick = mt5.symbol_info_tick(candidate)
                        if tick is None or (tick.bid <= 0 and tick.ask <= 0 and tick.last <= 0):
                            continue
                        px = tick.last if tick.last > 0 else (tick.bid + tick.ask) / 2.0
                        # Reject equity tickers named GOLD (e.g. Barrick Gold ~$40) for Spot Gold XAUUSD
                        if pair_upper == "XAUUSD" and px < 200.0:
                            continue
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
        if price <= 0 or (tick.bid <= 0 and tick.ask <= 0):
            return None
        if pair.upper() == "XAUUSD" and price < 200.0:
            return None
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

        # Convert MT5 server epoch (EET/EEST wall-clock on MetaQuotes-Demo) -> true UTC
        dt_naive = pd.to_datetime(df["time"], unit="s")
        try:
            localized = dt_naive.dt.tz_localize("Europe/Athens", ambiguous="NaT", nonexistent="shift_forward")
            dt_utc = localized.dt.tz_convert("UTC")
            if dt_utc.isna().any():
                dt_utc = dt_utc.fillna((dt_naive - pd.Timedelta(hours=2)).dt.tz_localize("UTC"))
            df["datetime"] = dt_utc
        except Exception:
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
