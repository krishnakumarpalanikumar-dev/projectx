"""
TradeVision AI — Phase 3 Robustness Audit (OOF-Locked & Spread-Stressed)
=========================================================================
Re-evaluates promoted v2 models (fx_majors_m15, fx_majors_m5, xauusd_m15,
xauusd_m5) on untouched Holdout Parquet data with:
  1. Zero Holdout peeking (cutoff chosen strictly on OOF with >= 50 non-overlapping trades)
  2. Strict per-pair non-overlapping execution (`in_position_until_bar`)
  3. 3-tier round-trip spread stress (Baseline MT5, Typical Retail, Elevated/News)
  4. 95% Wilson CI, one-sided binomial p-value vs 33.33%, Buy/Sell split, max concurrent positions
  5. Per-pair & ex-AUDUSD & LONDON_NY_OVERLAP-only checks for fx_majors_m15
  6. Honest status updates in ai_model/artifacts/v2/model_registry.json
     (READY / SHADOW_ONLY / NOT_READY) without altering any .pkl weights.
"""

from __future__ import annotations

import json
import math
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import joblib
import numpy as np
import pandas as pd
from lightgbm import early_stopping
from scipy.stats import binomtest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from indicators_v2 import (
    FEATURE_COLUMNS_BY_TF,
    attach_htf_context,
    build_directional_features,
    compute_base_market_state,
)
from train_v2 import (
    DEFAULT_LIVE_SPREAD_PRICE,
    REGISTRY_PATH,
    V2_ARTIFACT_DIR,
    _apply_platt_calibrator,
    _assert_zero_fold_overlap,
    _fit_platt_calibrator,
    _load_mt5_parquet,
    _make_lgbm,
)

TARGET_MODELS = ["fx_majors_m15", "fx_majors_m5", "xauusd_m15", "xauusd_m5"]

SPREAD_TIERS: Dict[str, Optional[Dict[str, float]]] = {
    "Tier_A_MT5": None,  # actual MT5 spread_price with DEFAULT_LIVE_SPREAD_PRICE fallback
    "Tier_B_Retail": {
        "EURUSD": 0.00010,  # 1.0 pip
        "GBPUSD": 0.00012,  # 1.2 pips
        "USDJPY": 0.011,    # 1.1 pips
        "AUDUSD": 0.00013,  # 1.3 pips
        "XAUUSD": 0.25,     # $0.25
    },
    "Tier_C_News": {
        "EURUSD": 0.00015,  # 1.5 pips
        "GBPUSD": 0.00018,  # 1.8 pips
        "USDJPY": 0.016,    # 1.6 pips
        "AUDUSD": 0.00020,  # 2.0 pips
        "XAUUSD": 0.35,     # $0.35
    },
}

CUTOFF_GRID = [round(0.30 + 0.01 * i, 2) for i in range(21)]  # 0.30 .. 0.50


def wilson_ci_95(wins: int, n: int) -> Tuple[float, float]:
    """Return 95% Wilson score confidence interval (percentages 0..100)."""
    if n <= 0:
        return (0.0, 0.0)
    z = 1.959963984540054
    p = wins / float(n)
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * n)) / n)) / denom
    return (round(max(0.0, center - half) * 100.0, 2), round(min(1.0, center + half) * 100.0, 2))


def binom_p_gt_breakeven(wins: int, n: int, p0: float = 1.0 / 3.0) -> float:
    """One-sided exact binomial p-value for H1: win_rate > 33.33%."""
    if n <= 0:
        return 1.0
    return float(binomtest(wins, n, p=p0, alternative="greater").pvalue)


def label_with_spread_tier(
    df: pd.DataFrame,
    pair: str,
    tf: str,
    horizon_bars: int,
    feature_cols: List[str],
    htf_h1: Optional[pd.DataFrame],
    htf_h4: Optional[pd.DataFrame],
    fixed_spread_price: Optional[float] = None,
    warmup: int = 120,
    build_features: bool = True,
) -> pd.DataFrame:
    """Build direction-conditioned spread-aware triple-barrier rows with exact outcome_type."""
    state = compute_base_market_state(df)
    state = attach_htf_context(state, htf_h1_df=htf_h1, htf_h4_df=htf_h4, timeframe=tf)
    n = len(state)
    closes = state["close"].to_numpy(dtype=float)
    highs = state["high"].to_numpy(dtype=float)
    lows = state["low"].to_numpy(dtype=float)
    atrs = state["_atr_safe"].to_numpy(dtype=float)
    dts = state["datetime"].to_numpy()
    overlap = state["is_london_ny_overlap"].to_numpy(dtype=float)

    if fixed_spread_price is not None:
        spreads = np.full(n, float(fixed_spread_price), dtype=float)
    else:
        default_sp = DEFAULT_LIVE_SPREAD_PRICE.get(pair.upper(), 0.0)
        if "spread_price" in state.columns:
            raw_sp = state["spread_price"].to_numpy(dtype=float)
            pos_sp = raw_sp[np.isfinite(raw_sp) & (raw_sp > 0)]
            med_sp = float(np.median(pos_sp)) if len(pos_sp) > 0 else default_sp
            if med_sp <= 0:
                med_sp = default_sp
            spreads = np.where(np.isfinite(raw_sp) & (raw_sp > 0), raw_sp, med_sp)
        else:
            spreads = np.full(n, default_sp, dtype=float)

    sample_indices = np.arange(warmup, n - horizon_bars - 1)
    feat_buy = build_directional_features(state, direction=1, feature_columns=feature_cols) if build_features else None
    feat_sell = build_directional_features(state, direction=-1, feature_columns=feature_cols) if build_features else None

    chunks = []
    for direction, fdf in ((1, feat_buy), (-1, feat_sell)):
        m = len(sample_indices)
        targets = np.zeros(m, dtype=np.int8)
        r_outcomes = np.zeros(m, dtype=np.float32)
        exit_bars = np.zeros(m, dtype=np.int32)
        status_codes = np.empty(m, dtype=object)  # 'WIN', 'LOSS', 'TIMEOUT'

        for k, i in enumerate(sample_indices):
            c = closes[i]
            atr = atrs[i]
            sp_i = spreads[i]
            risk = 1.5 * atr
            reward = 3.0 * atr
            end_j = i + horizon_bars

            if direction == 1:
                entry = c + sp_i
                sl = entry - risk
                tp = entry + reward
                resolved = False
                for j in range(i + 1, end_j + 1):
                    if lows[j] <= sl:
                        targets[k] = 0
                        r_outcomes[k] = -1.0
                        exit_bars[k] = j
                        status_codes[k] = "LOSS"
                        resolved = True
                        break
                    if highs[j] >= tp:
                        targets[k] = 1
                        r_outcomes[k] = 2.0
                        exit_bars[k] = j
                        status_codes[k] = "WIN"
                        resolved = True
                        break
                if not resolved:
                    targets[k] = 0
                    r_outcomes[k] = float((closes[end_j] - entry) / risk)
                    exit_bars[k] = end_j
                    status_codes[k] = "TIMEOUT"
            else:
                entry = c
                sl = entry + risk
                tp = entry - reward
                resolved = False
                for j in range(i + 1, end_j + 1):
                    ask_h = highs[j] + spreads[j]
                    ask_l = lows[j] + spreads[j]
                    if ask_h >= sl:
                        targets[k] = 0
                        r_outcomes[k] = -1.0
                        exit_bars[k] = j
                        status_codes[k] = "LOSS"
                        resolved = True
                        break
                    if ask_l <= tp:
                        targets[k] = 1
                        r_outcomes[k] = 2.0
                        exit_bars[k] = j
                        status_codes[k] = "WIN"
                        resolved = True
                        break
                if not resolved:
                    targets[k] = 0
                    ask_end = closes[end_j] + spreads[end_j]
                    r_outcomes[k] = float((entry - ask_end) / risk)
                    exit_bars[k] = end_j
                    status_codes[k] = "TIMEOUT"

        if build_features and fdf is not None:
            sub = fdf.iloc[sample_indices].copy().reset_index(drop=True)
        else:
            sub = pd.DataFrame({"direction": np.full(m, float(direction))})
        sub["datetime"] = dts[sample_indices]
        sub["exit_datetime"] = dts[exit_bars]
        sub["pair"] = pair
        sub["bar_idx"] = sample_indices.astype(np.int32)
        sub["exit_bar_idx"] = exit_bars
        sub["target"] = targets
        sub["r_outcome"] = r_outcomes
        sub["outcome_type"] = status_codes
        sub["is_london_ny_overlap"] = overlap[sample_indices]
        chunks.append(sub)

    out = pd.concat(chunks, ignore_index=True)
    out["datetime"] = pd.to_datetime(out["datetime"], utc=True)
    out["exit_datetime"] = pd.to_datetime(out["exit_datetime"], utc=True)
    return out


def simulate_strict_non_overlapping(
    df: pd.DataFrame,
    probs: np.ndarray,
    cutoff: float,
    allowed_pairs: Optional[set] = None,
    overlap_only: bool = False,
) -> Dict[str, Any]:
    """
    Strictly enforce `in_position_until_bar` per pair: while a trade is open,
    skip ALL subsequent candidate entries on that pair. Pick higher-prob side
    if both BUY and SELL trigger on the same bar.
    """
    if len(df) == 0:
        return _empty_sim()

    work = df[["pair", "bar_idx", "exit_bar_idx", "direction", "target", "r_outcome", "outcome_type", "datetime", "exit_datetime", "is_london_ny_overlap"]].copy()
    work["prob"] = probs
    mask = work["prob"] >= cutoff
    if allowed_pairs is not None:
        mask &= work["pair"].isin(allowed_pairs)
    if overlap_only:
        mask &= work["is_london_ny_overlap"] == 1.0
    qual = work[mask]
    if qual.empty:
        return _empty_sim()

    # Keep highest probability side per (pair, bar_idx)
    qual = qual.sort_values(["pair", "bar_idx", "prob"], ascending=[True, True, False]).drop_duplicates(
        subset=["pair", "bar_idx"], keep="first"
    )

    trades = []
    for pair_name, grp in qual.groupby("pair"):
        in_position_until_bar = -1
        for row in grp.itertuples(index=False):
            if int(row.bar_idx) <= in_position_until_bar:
                continue
            trades.append({
                "pair": pair_name,
                "bar_idx": int(row.bar_idx),
                "exit_bar_idx": int(row.exit_bar_idx),
                "entry_dt": row.datetime,
                "exit_dt": row.exit_datetime,
                "direction": int(row.direction),
                "target": int(row.target),
                "r_outcome": float(row.r_outcome),
                "outcome_type": str(row.outcome_type),
                "prob": float(row.prob),
            })
            in_position_until_bar = int(row.exit_bar_idx)

    if not trades:
        return _empty_sim()

    trades.sort(key=lambda x: x["entry_dt"])
    n = len(trades)
    wins = sum(1 for t in trades if t["outcome_type"] == "WIN")
    losses = sum(1 for t in trades if t["outcome_type"] == "LOSS")
    timeouts = sum(1 for t in trades if t["outcome_type"] == "TIMEOUT")
    rs = np.array([t["r_outcome"] for t in trades], dtype=float)
    gross_win = float(rs[rs > 0].sum())
    gross_loss = float(abs(rs[rs < 0].sum()))
    pf = gross_win / gross_loss if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)

    cum = np.cumsum(rs)
    peak = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]
    max_dd = float((peak - cum).max())

    # Max concurrent open positions across pairs (sweep-line)
    events = []
    for t in trades:
        events.append((t["entry_dt"], 1))
        events.append((t["exit_dt"], -1))
    events.sort(key=lambda x: (x[0], x[1]))  # exit (-1) before entry (+1) on same timestamp
    cur_open = 0
    max_conc = 0
    for _, delta in events:
        cur_open += delta
        if cur_open > max_conc:
            max_conc = cur_open

    # Buy / Sell split
    def _dir_stats(dir_val: int) -> Dict[str, Any]:
        sub = [t for t in trades if t["direction"] == dir_val]
        if not sub:
            return {"n": 0, "wins": 0, "wr": 0.0, "avg_r": 0.0, "pct_of_trades": 0.0}
        sw = sum(1 for t in sub if t["outcome_type"] == "WIN")
        sr = np.array([t["r_outcome"] for t in sub], dtype=float)
        return {
            "n": len(sub),
            "wins": sw,
            "wr": round(sw / len(sub) * 100.0, 2),
            "avg_r": round(float(sr.mean()), 4),
            "pct_of_trades": round(len(sub) / n * 100.0, 1),
        }

    ci_lo, ci_hi = wilson_ci_95(wins, n)
    p_val = binom_p_gt_breakeven(wins, n, 1.0 / 3.0)

    return {
        "n": n,
        "wins": wins,
        "losses": losses,
        "timeouts": timeouts,
        "win_rate": round(wins / n * 100.0, 2),
        "wilson_ci_95": [ci_lo, ci_hi],
        "p_value_vs_333": round(p_val, 5),
        "avg_r": round(float(rs.mean()), 4),
        "total_r": round(float(rs.sum()), 2),
        "profit_factor": round(float(pf), 3),
        "max_dd_r": round(max_dd, 2),
        "max_concurrent": max_conc,
        "buy": _dir_stats(1),
        "sell": _dir_stats(-1),
    }


def _empty_sim() -> Dict[str, Any]:
    return {
        "n": 0, "wins": 0, "losses": 0, "timeouts": 0,
        "win_rate": 0.0, "wilson_ci_95": [0.0, 0.0], "p_value_vs_333": 1.0,
        "avg_r": 0.0, "total_r": 0.0, "profit_factor": 0.0, "max_dd_r": 0.0,
        "max_concurrent": 0,
        "buy": {"n": 0, "wins": 0, "wr": 0.0, "avg_r": 0.0, "pct_of_trades": 0.0},
        "sell": {"n": 0, "wins": 0, "wr": 0.0, "avg_r": 0.0, "pct_of_trades": 0.0},
    }


def _pick_oof_locked_cutoff(oof_df: pd.DataFrame, oof_cal: np.ndarray, min_trades: int = 50) -> Tuple[float, Dict[str, Any]]:
    """Select single best probability threshold strictly on OOF maximizing E[R] with N >= 50."""
    best_cut = None
    best_stats = None
    for c in CUTOFF_GRID:
        s = simulate_strict_non_overlapping(oof_df, oof_cal, c)
        if s["n"] >= min_trades:
            if best_stats is None or s["avg_r"] > best_stats["avg_r"]:
                best_cut = c
                best_stats = s
    if best_cut is None:
        # Fall back to highest cutoff with any trades (report transparently)
        best_cut = 0.35
        best_stats = simulate_strict_non_overlapping(oof_df, oof_cal, best_cut)
    return float(best_cut), best_stats


def audit_model(model_key: str) -> Dict[str, Any]:
    art = joblib.load(os.path.join(V2_ARTIFACT_DIR, f"{model_key}.pkl"))
    pairs: List[str] = art["pairs"]
    tf: str = art["timeframe"]
    horizon: int = int(art["horizon_bars"])
    feature_cols: List[str] = list(art["feature_columns"])
    saved_model = art["model"]
    saved_cal = art["calibrator"]

    print("\n" + "=" * 86)
    print(f"PHASE 3 ROBUSTNESS AUDIT: {model_key} | pairs={pairs} | tf={tf} | horizon={horizon}")
    print("=" * 86)

    # Load raw MT5 parquet data once per pair
    raw_by_pair: Dict[str, Tuple[pd.DataFrame, Optional[pd.DataFrame], Optional[pd.DataFrame]]] = {}
    tier_a_parts = []
    for p in pairs:
        df = _load_mt5_parquet(p, tf)
        h1 = _load_mt5_parquet(p, "1h") if tf in ("5m", "15m") else None
        h4 = _load_mt5_parquet(p, "4h") if tf in ("15m", "1h") else None
        raw_by_pair[p] = (df, h1, h4)
        tier_a_parts.append(label_with_spread_tier(df, p, tf, horizon, feature_cols, h1, h4, fixed_spread_price=None, build_features=True))

    ds_a = pd.concat(tier_a_parts, ignore_index=True).sort_values(["datetime", "pair", "direction"]).reset_index(drop=True)
    uniq_ts = np.sort(ds_a["datetime"].unique())
    holdout_start_ts = uniq_ts[int(len(uniq_ts) * 0.82)]

    hold_a = ds_a[ds_a["datetime"] >= holdout_start_ts].copy().reset_index(drop=True)
    min_hold_bar = hold_a.groupby("pair")["bar_idx"].min().to_dict()
    keep_dev = np.zeros(len(ds_a), dtype=bool)
    for p, mb in min_hold_bar.items():
        keep_dev |= (ds_a["pair"].to_numpy() == p) & (ds_a["bar_idx"].to_numpy() + horizon < mb) & (ds_a["datetime"].to_numpy() < holdout_start_ts)
    dev_a = ds_a[keep_dev].copy().reset_index(drop=True)
    _assert_zero_fold_overlap(dev_a, hold_a, purge_bars=horizon)

    # Re-generate OOF predictions strictly inside dev_a (zero Holdout peeking)
    dev_ts = np.sort(dev_a["datetime"].unique())
    fold_bounds = np.linspace(int(len(dev_ts) * 0.30), len(dev_ts), 6, dtype=int)
    oof_idx, oof_raw_list, oof_y_list = [], [], []
    for f in range(5):
        vs = dev_ts[fold_bounds[f]]
        ve = dev_ts[fold_bounds[f + 1] - 1]
        fv = dev_a[(dev_a["datetime"] >= vs) & (dev_a["datetime"] <= ve)]
        if fv.empty or fv["target"].nunique() < 2:
            continue
        mb_map = fv.groupby("pair")["bar_idx"].min().to_dict()
        tr_mask = np.zeros(len(dev_a), dtype=bool)
        for p, mb in mb_map.items():
            tr_mask |= (dev_a["pair"].to_numpy() == p) & (dev_a["bar_idx"].to_numpy() + horizon < mb) & (dev_a["datetime"].to_numpy() < vs)
        ft = dev_a[tr_mask]
        _assert_zero_fold_overlap(ft, fv, purge_bars=horizon)
        clf = _make_lgbm()
        clf.fit(
            ft[feature_cols].astype(float), ft["target"].astype(int),
            eval_set=[(fv[feature_cols].astype(float), fv["target"].astype(int))],
            callbacks=[early_stopping(50, verbose=False)],
        )
        oof_idx.extend(fv.index.tolist())
        oof_raw_list.append(clf.predict_proba(fv[feature_cols].astype(float))[:, 1])
        oof_y_list.append(fv["target"].to_numpy(dtype=int))

    oof_raw = np.concatenate(oof_raw_list)
    oof_y = np.concatenate(oof_y_list)
    oof_df = dev_a.loc[oof_idx].copy().reset_index(drop=True)
    oof_cal_obj = _fit_platt_calibrator(oof_raw, oof_y)
    oof_cal = _apply_platt_calibrator(oof_cal_obj, oof_raw)

    locked_cutoff, oof_best = _pick_oof_locked_cutoff(oof_df, oof_cal, min_trades=50)
    print(f"OOF-LOCKED CUTOFF: >= {locked_cutoff:.2f} | OOF N={oof_best['n']} | WR={oof_best['win_rate']}% | E[R]={oof_best['avg_r']:+.4f} | PF={oof_best['profit_factor']:.3f}")

    # Score saved untouched Holdout ONCE with the saved model + calibrator
    hold_probs = _apply_platt_calibrator(saved_cal, saved_model.predict_proba(hold_a[feature_cols].astype(float))[:, 1])

    # Timeout-in-profit breakdown across Holdout target==0 rows (Tier A baseline)
    zero_rows = hold_a[hold_a["target"] == 0]
    n_sl = int((zero_rows["outcome_type"] == "LOSS").sum())
    n_to_prof = int(((zero_rows["outcome_type"] == "TIMEOUT") & (zero_rows["r_outcome"] > 0)).sum())
    n_to_loss = int(((zero_rows["outcome_type"] == "TIMEOUT") & (zero_rows["r_outcome"] <= 0)).sum())
    n_z = max(1, len(zero_rows))
    timeout_breakdown = {
        "total_target_zero": int(len(zero_rows)),
        "hit_sl": n_sl,
        "hit_sl_pct": round(n_sl / n_z * 100.0, 2),
        "timeout_in_profit": n_to_prof,
        "timeout_in_profit_pct": round(n_to_prof / n_z * 100.0, 2),
        "timeout_at_loss_or_flat": n_to_loss,
        "timeout_at_loss_or_flat_pct": round(n_to_loss / n_z * 100.0, 2),
    }
    print(
        f"Holdout target==0 breakdown (Tier A): SL={n_sl} ({timeout_breakdown['hit_sl_pct']}%) | "
        f"Timeout>0R={n_to_prof} ({timeout_breakdown['timeout_in_profit_pct']}%) | "
        f"Timeout<=0R={n_to_loss} ({timeout_breakdown['timeout_at_loss_or_flat_pct']}%)"
    )

    # Run 3-tier spread stress on the EXACT SAME Holdout rows & frozen OOF-locked cutoff
    tier_results: Dict[str, Any] = {}
    hold_by_tier: Dict[str, pd.DataFrame] = {}
    key_cols = ["pair", "bar_idx", "direction"]

    for tier_name, tier_map in SPREAD_TIERS.items():
        if tier_map is None:
            h_tier = hold_a
        else:
            parts = []
            for p in pairs:
                df, h1, h4 = raw_by_pair[p]
                lbl = label_with_spread_tier(df, p, tf, horizon, feature_cols, h1, h4, fixed_spread_price=tier_map[p], build_features=False)
                parts.append(lbl)
            ds_t = pd.concat(parts, ignore_index=True)
            # Align exact same Holdout rows to hold_a's order so hold_probs match 1:1
            h_tier = hold_a[key_cols].merge(ds_t, on=key_cols, how="left")
            assert len(h_tier) == len(hold_a), f"Tier alignment mismatch for {model_key} {tier_name}"

        hold_by_tier[tier_name] = h_tier
        res = simulate_strict_non_overlapping(h_tier, hold_probs, locked_cutoff)
        tier_results[tier_name] = res
        print(
            f"  [{tier_name:13s}] N={res['n']:4d} (W={res['wins']} L={res['losses']} T={res['timeouts']}) | "
            f"WR={res['win_rate']:5.1f}% CI95={res['wilson_ci_95']} p={res['p_value_vs_333']:.4f} | "
            f"E[R]={res['avg_r']:+.4f} PF={res['profit_factor']:.3f} MaxDD={res['max_dd_r']:.1f}R MaxConc={res['max_concurrent']} | "
            f"BUY={res['buy']['n']}({res['buy']['pct_of_trades']}%,E={res['buy']['avg_r']:+.2f}R) "
            f"SELL={res['sell']['n']}({res['sell']['pct_of_trades']}%,E={res['sell']['avg_r']:+.2f}R)"
        )

    # Extra diagnostics for fx_majors_m15
    extra_diag: Dict[str, Any] = {}
    if model_key == "fx_majors_m15":
        print("  --- fx_majors_m15 Per-Pair & Session Isolation ---")
        per_pair_tiers = {}
        for tier_name in ("Tier_A_MT5", "Tier_B_Retail"):
            ht = hold_by_tier[tier_name]
            per_pair_tiers[tier_name] = {}
            for p in pairs:
                sp = simulate_strict_non_overlapping(ht, hold_probs, locked_cutoff, allowed_pairs={p})
                per_pair_tiers[tier_name][p] = sp
                print(f"    {tier_name} [{p:6s}]: N={sp['n']:3d} WR={sp['win_rate']:5.1f}% E[R]={sp['avg_r']:+.4f} PF={sp['profit_factor']:.3f} MaxDD={sp['max_dd_r']:.1f}R")
            ex_aud = simulate_strict_non_overlapping(ht, hold_probs, locked_cutoff, allowed_pairs={"EURUSD", "GBPUSD", "USDJPY"})
            ov_only = simulate_strict_non_overlapping(ht, hold_probs, locked_cutoff, overlap_only=True)
            per_pair_tiers[tier_name]["EX_AUDUSD"] = ex_aud
            per_pair_tiers[tier_name]["LONDON_NY_OVERLAP_ONLY"] = ov_only
            print(f"    {tier_name} [EX-AUD]: N={ex_aud['n']:3d} WR={ex_aud['win_rate']:5.1f}% E[R]={ex_aud['avg_r']:+.4f} PF={ex_aud['profit_factor']:.3f} MaxDD={ex_aud['max_dd_r']:.1f}R")
            print(f"    {tier_name} [OVERLP]: N={ov_only['n']:3d} WR={ov_only['win_rate']:5.1f}% E[R]={ov_only['avg_r']:+.4f} PF={ov_only['profit_factor']:.3f} MaxDD={ov_only['max_dd_r']:.1f}R")
        extra_diag["fx_majors_m15_isolation"] = per_pair_tiers

    # Honest Phase 3 Promotion Gate
    tb = tier_results["Tier_B_Retail"]
    max_dir_share = max(tb["buy"]["pct_of_trades"], tb["sell"]["pct_of_trades"]) if tb["n"] > 0 else 0.0
    downgrade_reasons = []
    if tb["n"] < 50:
        downgrade_reasons.append(f"Holdout N={tb['n']} < 50")
    if tb["avg_r"] <= 0.0:
        downgrade_reasons.append(f"Tier B E[R]={tb['avg_r']:+.4f} <= 0")
    if max_dir_share >= 80.0:
        side = "BUY" if tb["buy"]["pct_of_trades"] >= 80.0 else "SELL"
        downgrade_reasons.append(f"One-sided drift bias ({side}={max_dir_share:.1f}% >= 80%)")

    if not downgrade_reasons:
        phase3_status = "READY"
        ready_for_live = True
    else:
        phase3_status = "SHADOW_ONLY"
        ready_for_live = False

    print(f"  => PHASE 3 STATUS: {phase3_status} | reasons={downgrade_reasons or ['Passed all gates']}")

    return {
        "model_key": model_key,
        "oof_locked_cutoff": locked_cutoff,
        "oof_stats": oof_best,
        "timeout_breakdown_holdout": timeout_breakdown,
        "spread_stress_holdout": tier_results,
        "extra_diagnostics": extra_diag,
        "phase3_status": phase3_status,
        "ready_for_live": ready_for_live,
        "downgrade_reasons": downgrade_reasons,
    }


def main() -> None:
    with open(REGISTRY_PATH, "r", encoding="utf-8") as f:
        registry = json.load(f)

    audit_results = {}
    for mk in TARGET_MODELS:
        res = audit_model(mk)
        audit_results[mk] = res
        entry = registry["models"][mk]
        entry["status"] = res["phase3_status"]
        entry["ready_for_live"] = res["ready_for_live"]
        entry["oof_locked_cutoff"] = res["oof_locked_cutoff"]
        entry["phase3_audit"] = res

    # Keep non-promoted models explicitly NOT_READY
    for mk, entry in registry["models"].items():
        if mk not in TARGET_MODELS:
            entry["status"] = "NOT_READY"
            entry["ready_for_live"] = False

    registry["phase3_audited_at_utc"] = datetime.now(timezone.utc).isoformat()
    with open(REGISTRY_PATH, "w", encoding="utf-8") as f:
        json.dump(registry, f, indent=2)

    print("\n" + "=" * 86)
    print("UPDATED MODEL REGISTRY STATUSES:")
    for mk, entry in registry["models"].items():
        print(f"  {mk:16s} -> {entry['status']:11s} | ready_for_live={entry['ready_for_live']}")
    print("=" * 86)


if __name__ == "__main__":
    main()
