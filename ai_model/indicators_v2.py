"""
TradeVision AI — Scale-Invariant, Trade-Relative Feature Engine (v2)
====================================================================
Computes strictly causal, direction-conditioned features parameterized by
`direction` (+1 = BUY, -1 = SELL) with ZERO raw price-unit columns.
All rolling structure barriers, PDH/PDL levels, and HTF contexts are shifted
so future bars can never leak into row `t`.
"""

from typing import Dict, List, Optional

import numpy as np
import pandas as pd

# Base scale-free features shared across every v2 model (30 columns)
BASE_FEATURES_V2: List[str] = [
    # ATR-normalized, direction-aligned momentum & trend
    "dir_ema20_dist_atr",
    "dir_ema50_dist_atr",
    "dir_macd_atr",
    "dir_macd_signal_atr",
    "dir_macd_hist_atr",
    "dir_macd_hist_slope_atr",
    "dir_rsi_centered",
    "dir_rsi_slope",
    "dir_ret_1_atr",
    "dir_ret_3_atr",
    "dir_ret_6_atr",
    # Market structure & S/R room (in ATR units, strictly causal)
    "room_to_barrier_20_atr",
    "room_to_barrier_50_atr",
    "room_to_barrier_100_atr",
    "dist_from_invalidation_20_atr",
    "dist_from_invalidation_50_atr",
    "room_to_pdl_pdh_atr",
    "dist_from_pdl_pdh_atr",
    # Regime, candle structure, volume & session context
    "adx_14",
    "atr_ratio_14_100",
    "rel_volume",
    "dir_body_ratio",
    "favorable_wick_ratio",
    "adverse_wick_ratio",
    "hour_sin",
    "hour_cos",
    "dow_sin",
    "dow_cos",
    "is_london_ny_overlap",
    "direction",
]

FEATURES_M5: List[str] = BASE_FEATURES_V2 + [
    "dir_h1_ema20_dist_atr",
    "dir_h1_ema20_slope_atr",
]

FEATURES_M15: List[str] = BASE_FEATURES_V2 + [
    "dir_h1_ema20_dist_atr",
    "dir_h1_ema20_slope_atr",
    "dir_h4_ema20_dist_atr",
]

FEATURES_H1: List[str] = BASE_FEATURES_V2 + [
    "dir_h4_ema20_dist_atr",
]

FEATURE_COLUMNS_BY_TF: Dict[str, List[str]] = {
    "5m": FEATURES_M5,
    "15m": FEATURES_M15,
    "1h": FEATURES_H1,
}

# Banned raw unnormalized price-unit columns (explicitly asserted in tests)
BANNED_RAW_PRICE_COLUMNS = {"macd", "macd_signal", "macd_hist", "macd_hist_slope", "atr", "atr_pct"}


def _wilder_ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(alpha=1.0 / float(period), adjust=False).mean()


def _compute_adx_scaled(high_s: pd.Series, low_s: pd.Series, close_s: pd.Series, period: int = 14) -> pd.Series:
    """Compute causal Wilder ADX(14) scaled to [0.0, 1.0]."""
    prev_high = high_s.shift(1)
    prev_low = low_s.shift(1)
    prev_close = close_s.shift(1)

    up_move = high_s - prev_high
    down_move = prev_low - low_s

    plus_dm = pd.Series(np.where((up_move > down_move) & (up_move > 0.0), up_move, 0.0), index=high_s.index)
    minus_dm = pd.Series(np.where((down_move > up_move) & (down_move > 0.0), down_move, 0.0), index=high_s.index)

    tr = pd.concat(
        [
            high_s - low_s,
            (high_s - prev_close).abs(),
            (low_s - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)

    atr_w = _wilder_ema(tr, period).replace(0.0, np.nan)
    plus_di = 100.0 * (_wilder_ema(plus_dm, period) / atr_w)
    minus_di = 100.0 * (_wilder_ema(minus_dm, period) / atr_w)
    di_sum = (plus_di + minus_di).replace(0.0, np.nan)
    dx = (100.0 * (plus_di - minus_di).abs() / di_sum).fillna(0.0)
    adx = _wilder_ema(dx, period) / 100.0
    return adx.replace([np.inf, -np.inf], 0.0).fillna(0.0).clip(0.0, 1.0)


def compute_base_market_state(df: pd.DataFrame) -> pd.DataFrame:
    """
    Compute direction-independent causal indicators, rolling barriers, and
    completed previous UTC day High/Low (PDH/PDL). Does not include any
    future information.
    """
    if df is None or df.empty:
        return pd.DataFrame()

    out = df.copy()
    out["datetime"] = pd.to_datetime(out["datetime"], utc=True, errors="coerce")
    out = out.dropna(subset=["datetime"]).sort_values("datetime").reset_index(drop=True)

    open_s = out["open"].astype(float)
    high_s = out["high"].astype(float)
    low_s = out["low"].astype(float)
    close_s = out["close"].astype(float)
    vol_s = out["volume"].astype(float) if "volume" in out.columns else pd.Series(0.0, index=out.index)

    # EMAs
    out["ema_20"] = close_s.ewm(span=20, adjust=False).mean()
    out["ema_50"] = close_s.ewm(span=50, adjust=False).mean()

    # MACD (internal intermediates only — NEVER exported as raw model features)
    ema_12 = close_s.ewm(span=12, adjust=False).mean()
    ema_26 = close_s.ewm(span=26, adjust=False).mean()
    out["_macd_raw"] = ema_12 - ema_26
    out["_macd_signal_raw"] = out["_macd_raw"].ewm(span=9, adjust=False).mean()
    out["_macd_hist_raw"] = out["_macd_raw"] - out["_macd_signal_raw"]
    out["_macd_hist_slope_raw"] = out["_macd_hist_raw"].diff().fillna(0.0)

    # Wilder RSI (14)
    delta = close_s.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = _wilder_ema(gain, 14)
    avg_loss = _wilder_ema(loss, 14).replace(0.0, 1e-9)
    rs = avg_gain / avg_loss
    out["rsi"] = (100.0 - (100.0 / (1.0 + rs))).fillna(50.0)
    out["_rsi_slope_raw"] = out["rsi"].diff().fillna(0.0)

    # ATR (14) — SMA True Range aligned with live trade level calculation
    prev_close = close_s.shift(1)
    tr = pd.concat(
        [
            high_s - low_s,
            (high_s - prev_close).abs(),
            (low_s - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    out["atr"] = tr.rolling(window=14, min_periods=1).mean().fillna(0.0)
    atr_mean_100 = out["atr"].rolling(window=100, min_periods=14).mean()
    out["_atr_safe"] = np.maximum(out["atr"].to_numpy(dtype=float), np.maximum(close_s.to_numpy(dtype=float) * 1e-6, 1e-9))

    out["atr_ratio_14_100"] = (
        (out["atr"] / atr_mean_100.replace(0.0, np.nan))
        .replace([np.inf, -np.inf], 1.0)
        .fillna(1.0)
        .clip(0.0, 10.0)
    )

    # ADX (14) scaled 0..1
    out["adx_14"] = _compute_adx_scaled(high_s, low_s, close_s, period=14)

    # Relative volume (safe fallback 1.0 if missing/zero)
    vol_mean_20 = vol_s.rolling(window=20, min_periods=5).mean()
    has_vol = (vol_mean_20 > 0) & np.isfinite(vol_mean_20)
    out["rel_volume"] = pd.Series(
        np.where(has_vol, vol_s / vol_mean_20.replace(0.0, np.nan), 1.0),
        index=out.index,
    ).replace([np.inf, -np.inf], 1.0).fillna(1.0).clip(0.0, 10.0)

    # Rolling highs/lows strictly shifted by 1 bar (never include current candle)
    for win in (20, 50, 100):
        out[f"_roll_high_{win}"] = high_s.shift(1).rolling(window=win, min_periods=win).max()
        out[f"_roll_low_{win}"] = low_s.shift(1).rolling(window=win, min_periods=win).min()

    # Completed previous UTC day High / Low (PDH / PDL) — zero intraday lookahead
    utc_day = out["datetime"].dt.floor("D")
    daily = (
        pd.DataFrame({"utc_day": utc_day, "high": high_s, "low": low_s})
        .groupby("utc_day", sort=True)
        .agg(day_high=("high", "max"), day_low=("low", "min"))
    )
    daily["pdh"] = daily["day_high"].shift(1)
    daily["pdl"] = daily["day_low"].shift(1)
    out["_pdh"] = utc_day.map(daily["pdh"])
    out["_pdl"] = utc_day.map(daily["pdl"])

    # Candle geometry intermediates
    c_range = (high_s - low_s).to_numpy(dtype=float)
    eps_range = np.maximum(c_range, close_s.to_numpy(dtype=float) * 1e-7)
    eps_range = np.maximum(eps_range, 1e-9)
    body_top = np.maximum(open_s.to_numpy(dtype=float), close_s.to_numpy(dtype=float))
    body_bot = np.minimum(open_s.to_numpy(dtype=float), close_s.to_numpy(dtype=float))
    out["_signed_body_ratio"] = np.where(c_range > 0, (close_s.to_numpy(dtype=float) - open_s.to_numpy(dtype=float)) / eps_range, 0.0)
    out["_upper_wick_ratio"] = np.where(c_range > 0, (high_s.to_numpy(dtype=float) - body_top) / eps_range, 0.0)
    out["_lower_wick_ratio"] = np.where(c_range > 0, (body_bot - low_s.to_numpy(dtype=float)) / eps_range, 0.0)

    # Displacements (close[t] - close[t-k])
    for k in (1, 3, 6):
        out[f"_disp_{k}"] = (close_s - close_s.shift(k)).fillna(0.0)

    # Cyclical UTC time & London/NY overlap (13:00-17:00 UTC == 18:30-22:30 IST)
    frac_hour = out["datetime"].dt.hour.astype(float) + out["datetime"].dt.minute.astype(float) / 60.0
    dow = out["datetime"].dt.dayofweek.astype(float)
    out["hour_sin"] = np.sin(2.0 * np.pi * frac_hour / 24.0)
    out["hour_cos"] = np.cos(2.0 * np.pi * frac_hour / 24.0)
    out["dow_sin"] = np.sin(2.0 * np.pi * dow / 7.0)
    out["dow_cos"] = np.cos(2.0 * np.pi * dow / 7.0)
    utc_mins = out["datetime"].dt.hour * 60 + out["datetime"].dt.minute
    out["is_london_ny_overlap"] = ((utc_mins >= 780) & (utc_mins < 1020)).astype(float)

    return out


def _attach_causal_htf(
    base_df: pd.DataFrame,
    htf_df: Optional[pd.DataFrame],
    prefix: str,
    include_slope: bool = False,
) -> pd.DataFrame:
    """
    Attach completed HTF bar context via shift(+1) + merge_asof(direction='backward').
    Because MT5/yfinance bar timestamps denote bar OPEN time, shifting HTF values by +1
    ensures an intraday bar at time `t` only sees HTF bars that have already closed.
    """
    dist_col = f"_{prefix}_ema20_dist_atr_raw"
    slope_col = f"_{prefix}_ema20_slope_atr_raw"

    out = base_df.copy()
    if htf_df is None or htf_df.empty:
        out[dist_col] = 0.0
        if include_slope:
            out[slope_col] = 0.0
        return out

    h = htf_df.copy()
    h["datetime"] = pd.to_datetime(h["datetime"], utc=True, errors="coerce")
    h = h.dropna(subset=["datetime"]).sort_values("datetime").drop_duplicates(subset=["datetime"], keep="last").reset_index(drop=True)

    c = h["close"].astype(float)
    hi = h["high"].astype(float)
    lo = h["low"].astype(float)
    ema20 = c.ewm(span=20, adjust=False).mean()
    prev_c = c.shift(1)
    tr = pd.concat([hi - lo, (hi - prev_c).abs(), (lo - prev_c).abs()], axis=1).max(axis=1)
    atr = tr.rolling(14, min_periods=1).mean().fillna(0.0)
    atr_safe = np.maximum(atr.to_numpy(dtype=float), np.maximum(c.to_numpy(dtype=float) * 1e-6, 1e-9))

    htf_feats = pd.DataFrame({"datetime": h["datetime"]})
    # Shift by +1 completed HTF bar so the open-time matched bar never leaks its own close
    htf_feats[dist_col] = ((c.to_numpy(dtype=float) - ema20.to_numpy(dtype=float)) / atr_safe)
    htf_feats[dist_col] = htf_feats[dist_col].shift(1).replace([np.inf, -np.inf], 0.0).fillna(0.0).clip(-10.0, 10.0)
    if include_slope:
        slope = (ema20 - ema20.shift(1)).to_numpy(dtype=float) / atr_safe
        htf_feats[slope_col] = pd.Series(slope, index=h.index).shift(1).replace([np.inf, -np.inf], 0.0).fillna(0.0).clip(-10.0, 10.0)

    merged = pd.merge_asof(
        out.sort_values("datetime"),
        htf_feats.sort_values("datetime"),
        on="datetime",
        direction="backward",
    )
    merged[dist_col] = merged[dist_col].fillna(0.0)
    if include_slope:
        merged[slope_col] = merged[slope_col].fillna(0.0)
    return merged


def resample_causal_htf(df_1h: pd.DataFrame, rule: str = "4h") -> pd.DataFrame:
    """Resample ascending UTC 1h bars to 4h bars (label='left', closed='left')."""
    if df_1h is None or df_1h.empty:
        return pd.DataFrame()
    temp = df_1h.copy()
    temp["datetime"] = pd.to_datetime(temp["datetime"], utc=True, errors="coerce")
    temp = temp.dropna(subset=["datetime"]).sort_values("datetime").set_index("datetime")
    agg = (
        temp.resample(rule, label="left", closed="left")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .dropna(subset=["open", "high", "low", "close"])
        .reset_index()
    )
    return agg


def attach_htf_context(
    base_market_df: pd.DataFrame,
    htf_h1_df: Optional[pd.DataFrame] = None,
    htf_h4_df: Optional[pd.DataFrame] = None,
    timeframe: str = "1h",
) -> pd.DataFrame:
    """Attach strictly causal completed H1/H4 context columns onto base market state."""
    tf = (timeframe or "1h").lower().strip()
    out = base_market_df
    if tf in ("5m", "15m"):
        out = _attach_causal_htf(out, htf_h1_df, prefix="h1", include_slope=True)
    if tf in ("15m", "1h"):
        out = _attach_causal_htf(out, htf_h4_df, prefix="h4", include_slope=False)
    return out


def build_directional_features(
    state_df: pd.DataFrame,
    direction: int,
    feature_columns: Optional[List[str]] = None,
) -> pd.DataFrame:
    """
    Materialize scale-invariant, direction-aligned feature matrix for `direction`
    (+1 = BUY, -1 = SELL) from a `compute_base_market_state()` + `attach_htf_context()` DataFrame.
    """
    if direction not in (1, -1):
        raise ValueError(f"direction must be +1 or -1, got {direction}")

    d = float(direction)
    close_s = state_df["close"].to_numpy(dtype=float)
    atr_safe = state_df["_atr_safe"].to_numpy(dtype=float)

    def _clip10(arr: np.ndarray) -> np.ndarray:
        out = np.where(np.isfinite(arr), arr, 0.0)
        return np.clip(out, -10.0, 10.0)

    def _clip_room(arr: np.ndarray) -> np.ndarray:
        out = np.where(np.isfinite(arr), arr, 0.0)
        return np.clip(out, -10.0, 10.0)

    feat: Dict[str, np.ndarray] = {
        "dir_ema20_dist_atr": _clip10(d * (close_s - state_df["ema_20"].to_numpy(dtype=float)) / atr_safe),
        "dir_ema50_dist_atr": _clip10(d * (close_s - state_df["ema_50"].to_numpy(dtype=float)) / atr_safe),
        "dir_macd_atr": _clip10(d * state_df["_macd_raw"].to_numpy(dtype=float) / atr_safe),
        "dir_macd_signal_atr": _clip10(d * state_df["_macd_signal_raw"].to_numpy(dtype=float) / atr_safe),
        "dir_macd_hist_atr": _clip10(d * state_df["_macd_hist_raw"].to_numpy(dtype=float) / atr_safe),
        "dir_macd_hist_slope_atr": _clip10(d * state_df["_macd_hist_slope_raw"].to_numpy(dtype=float) / atr_safe),
        "dir_rsi_centered": np.clip(d * ((state_df["rsi"].to_numpy(dtype=float) - 50.0) / 50.0), -1.0, 1.0),
        "dir_rsi_slope": np.clip(d * (state_df["_rsi_slope_raw"].to_numpy(dtype=float) / 100.0), -1.0, 1.0),
        "dir_ret_1_atr": _clip10(d * state_df["_disp_1"].to_numpy(dtype=float) / atr_safe),
        "dir_ret_3_atr": _clip10(d * state_df["_disp_3"].to_numpy(dtype=float) / atr_safe),
        "dir_ret_6_atr": _clip10(d * state_df["_disp_6"].to_numpy(dtype=float) / atr_safe),
        "adx_14": np.clip(np.nan_to_num(state_df["adx_14"].to_numpy(dtype=float), nan=0.0), 0.0, 1.0),
        "atr_ratio_14_100": np.clip(np.nan_to_num(state_df["atr_ratio_14_100"].to_numpy(dtype=float), nan=1.0), 0.0, 10.0),
        "rel_volume": np.clip(np.nan_to_num(state_df["rel_volume"].to_numpy(dtype=float), nan=1.0), 0.0, 10.0),
        "dir_body_ratio": np.clip(d * np.nan_to_num(state_df["_signed_body_ratio"].to_numpy(dtype=float), nan=0.0), -1.0, 1.0),
        "favorable_wick_ratio": np.clip(
            np.nan_to_num(
                state_df["_lower_wick_ratio"].to_numpy(dtype=float) if direction == 1 else state_df["_upper_wick_ratio"].to_numpy(dtype=float),
                nan=0.0,
            ),
            0.0,
            1.0,
        ),
        "adverse_wick_ratio": np.clip(
            np.nan_to_num(
                state_df["_upper_wick_ratio"].to_numpy(dtype=float) if direction == 1 else state_df["_lower_wick_ratio"].to_numpy(dtype=float),
                nan=0.0,
            ),
            0.0,
            1.0,
        ),
        "hour_sin": np.nan_to_num(state_df["hour_sin"].to_numpy(dtype=float), nan=0.0),
        "hour_cos": np.nan_to_num(state_df["hour_cos"].to_numpy(dtype=float), nan=0.0),
        "dow_sin": np.nan_to_num(state_df["dow_sin"].to_numpy(dtype=float), nan=0.0),
        "dow_cos": np.nan_to_num(state_df["dow_cos"].to_numpy(dtype=float), nan=0.0),
        "is_london_ny_overlap": np.nan_to_num(state_df["is_london_ny_overlap"].to_numpy(dtype=float), nan=0.0),
        "direction": np.full(len(state_df), d, dtype=float),
    }

    # Market structure S/R room & invalidation distance (in ATRs)
    for win in (20, 50, 100):
        rh = state_df[f"_roll_high_{win}"].to_numpy(dtype=float)
        rl = state_df[f"_roll_low_{win}"].to_numpy(dtype=float)
        room = (rh - close_s) / atr_safe if direction == 1 else (close_s - rl) / atr_safe
        feat[f"room_to_barrier_{win}_atr"] = _clip_room(room)
        if win in (20, 50):
            inv = (close_s - rl) / atr_safe if direction == 1 else (rh - close_s) / atr_safe
            feat[f"dist_from_invalidation_{win}_atr"] = _clip_room(inv)

    # Completed previous UTC day High / Low (PDH / PDL)
    pdh = state_df["_pdh"].to_numpy(dtype=float)
    pdl = state_df["_pdl"].to_numpy(dtype=float)
    feat["room_to_pdl_pdh_atr"] = _clip_room((pdh - close_s) / atr_safe if direction == 1 else (close_s - pdl) / atr_safe)
    feat["dist_from_pdl_pdh_atr"] = _clip_room((close_s - pdl) / atr_safe if direction == 1 else (pdh - close_s) / atr_safe)

    # Optional HTF context features (if attached)
    if "_h1_ema20_dist_atr_raw" in state_df.columns:
        feat["dir_h1_ema20_dist_atr"] = _clip10(d * state_df["_h1_ema20_dist_atr_raw"].to_numpy(dtype=float))
    if "_h1_ema20_slope_atr_raw" in state_df.columns:
        feat["dir_h1_ema20_slope_atr"] = _clip10(d * state_df["_h1_ema20_slope_atr_raw"].to_numpy(dtype=float))
    if "_h4_ema20_dist_atr_raw" in state_df.columns:
        feat["dir_h4_ema20_dist_atr"] = _clip10(d * state_df["_h4_ema20_dist_atr_raw"].to_numpy(dtype=float))

    cols = list(feature_columns) if feature_columns is not None else [c for c in feat.keys()]
    df_out = pd.DataFrame({c: feat.get(c, np.zeros(len(state_df), dtype=float)) for c in cols}, index=state_df.index)
    # Final non-finite safety pass
    for c in df_out.columns:
        df_out[c] = np.nan_to_num(df_out[c].to_numpy(dtype=float), nan=0.0, posinf=10.0, neginf=-10.0)
    return df_out


def compute_v2_features_for_live(
    df: pd.DataFrame,
    direction: int,
    timeframe: str = "1h",
    htf_h1_df: Optional[pd.DataFrame] = None,
    htf_h4_df: Optional[pd.DataFrame] = None,
    feature_columns: Optional[List[str]] = None,
) -> pd.DataFrame:
    """Convenience helper computing causal v2 directional features for live inference."""
    state = compute_base_market_state(df)
    state = attach_htf_context(state, htf_h1_df=htf_h1_df, htf_h4_df=htf_h4_df, timeframe=timeframe)
    cols = feature_columns or FEATURE_COLUMNS_BY_TF.get((timeframe or "1h").lower().strip(), FEATURES_H1)
    return build_directional_features(state, direction=direction, feature_columns=cols)
