"""
TradeVision AI — Phase 5 Structural Triggers + Meta-Labeling (v4)
=================================================================
Evaluates 3 strictly causal M15 mechanical triggers across pooled FX Majors
(`EURUSD`, `GBPUSD`, `USDJPY`, `AUDUSD`) and `XAUUSD` separately:
  - Trigger A (`H1_EMA_PULLBACK`): Completed shifted H1 trend aligned +
      M15 touches/dips across ema_20, closes back in trend direction,
      favorable_wick_ratio >= 0.35.
  - Trigger B (`SWEEP_RECLAIM_H1` & `SWEEP_RECLAIM_RAW`): Causal liquidity
      sweep & reclaim of prior completed 20-bar low/high OR previous UTC day
      PDL/PDH (`low < level & close > level` for BUY; mirror for SELL).
  - Trigger C (`ASIAN_RANGE_BO`): M15 close breaking outside completed Asian
      session range (00:00-06:45 UTC) during 07:00-10:59 UTC with
      rel_volume >= 1.2 and H1 bias alignment.

Evaluates both 1:1.5 and 1:2.0 RR (horizon=24 bars, strict per-pair
`in_position_until_bar` non-overlapping execution) across Tier A/B/C spreads,
plus LONDON_NY_OVERLAP (13:00-17:00 UTC) breakdown, and optional purged
walk-forward LightGBM Meta-Labeling (OOF-locked top-50% filter).

Saves outputs strictly under ai_model/artifacts/v4/model_registry_v4.json.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import joblib
import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier, early_stopping

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from audit_v2_robustness import (
    SPREAD_TIERS,
    binom_p_gt_breakeven,
    simulate_strict_non_overlapping,
)
from indicators_v2 import (
    attach_htf_context,
    build_directional_features,
    compute_base_market_state,
)
from train_v2 import (
    DEFAULT_LIVE_SPREAD_PRICE,
    FX_MAJORS,
    _apply_platt_calibrator,
    _assert_zero_fold_overlap,
    _fit_platt_calibrator,
    _load_mt5_parquet,
)
from train_v3_session import get_time_blind_m15_features

V4_ARTIFACT_DIR = os.path.join(os.path.dirname(__file__), "artifacts", "v4")
V4_REGISTRY_PATH = os.path.join(V4_ARTIFACT_DIR, "model_registry_v4.json")

RR_CONFIGS = [
    {"name": "RR_1_1.5", "sl_mult": 1.5, "tp_mult": 2.25, "rr": 1.5, "be": 1.0 / 2.5},
    {"name": "RR_1_2.0", "sl_mult": 1.5, "tp_mult": 3.0,  "rr": 2.0, "be": 1.0 / 3.0},
]
HORIZON_BARS = 24
TRIGGER_NAMES = ["H1_EMA_PULLBACK", "SWEEP_RECLAIM_H1", "SWEEP_RECLAIM_RAW", "ASIAN_RANGE_BO"]


def make_meta_lgbm() -> LGBMClassifier:
    return LGBMClassifier(
        objective="binary",
        learning_rate=0.02,
        n_estimators=800,
        max_depth=3,
        num_leaves=7,
        min_child_samples=50,
        subsample=0.7,
        subsample_freq=1,
        colsample_bytree=0.7,
        reg_alpha=1.0,
        reg_lambda=20.0,
        random_state=42,
        n_jobs=4,
        verbose=-1,
    )


def compute_trigger_signals(state: pd.DataFrame) -> pd.DataFrame:
    """
    Compute strictly causal boolean trigger masks for Triggers A, B (H1 & raw), and C
    on a `compute_base_market_state` + `attach_htf_context(..., timeframe='15m')` DataFrame.
    Returns DataFrame with columns `{trig}_buy`, `{trig}_sell` aligned to `state.index`.
    """
    dts = pd.to_datetime(state["datetime"], utc=True)
    hrs = dts.dt.hour.to_numpy(dtype=int)
    utc_day = dts.dt.floor("D")

    o = state["open"].to_numpy(dtype=float)
    h = state["high"].to_numpy(dtype=float)
    l = state["low"].to_numpy(dtype=float)
    c = state["close"].to_numpy(dtype=float)
    ema20 = state["ema_20"].to_numpy(dtype=float)
    low_wick = state["_lower_wick_ratio"].to_numpy(dtype=float)
    up_wick = state["_upper_wick_ratio"].to_numpy(dtype=float)
    rel_vol = state["rel_volume"].to_numpy(dtype=float)

    h1_dist = state["_h1_ema20_dist_atr_raw"].to_numpy(dtype=float)
    h1_slope = state["_h1_ema20_slope_atr_raw"].to_numpy(dtype=float)
    h1_bull = (h1_dist > 0.0) & (h1_slope > 0.0)
    h1_bear = (h1_dist < 0.0) & (h1_slope < 0.0)

    rh20 = state["_roll_high_20"].to_numpy(dtype=float)
    rl20 = state["_roll_low_20"].to_numpy(dtype=float)
    pdh = state["_pdh"].to_numpy(dtype=float)
    pdl = state["_pdl"].to_numpy(dtype=float)

    in_active = (hrs >= 7) & (hrs < 17)
    in_bo_window = (hrs >= 7) & (hrs < 11)

    # Trigger A: H1_EMA_PULLBACK
    trig_a_buy = in_active & h1_bull & (l <= ema20) & (c > ema20) & (low_wick >= 0.35)
    trig_a_sell = in_active & h1_bear & (h >= ema20) & (c < ema20) & (up_wick >= 0.35)

    # Trigger B: SWEEP_RECLAIM (20-bar swing OR previous UTC day PDL/PDH)
    sweep_low = (np.isfinite(rl20) & (l < rl20) & (c > rl20)) | (np.isfinite(pdl) & (l < pdl) & (c > pdl))
    sweep_high = (np.isfinite(rh20) & (h > rh20) & (c < rh20)) | (np.isfinite(pdh) & (h > pdh) & (c < pdh))
    trig_b_raw_buy = in_active & sweep_low
    trig_b_raw_sell = in_active & sweep_high
    trig_b_h1_buy = trig_b_raw_buy & h1_bull
    trig_b_h1_sell = trig_b_raw_sell & h1_bear

    # Trigger C: ASIAN_RANGE_BO — completed 00:00..06:45 UTC range strictly BEFORE 07:00 UTC
    asian_mask = hrs < 7
    asian_df = (
        pd.DataFrame({"utc_day": utc_day[asian_mask], "high": h[asian_mask], "low": l[asian_mask]})
        .groupby("utc_day", sort=True)
        .agg(asian_high=("high", "max"), asian_low=("low", "min"), cnt=("high", "size"))
    )
    # Require at least 16 bars (~4h) of Asian session quotes so incomplete partial days are skipped
    asian_df = asian_df[asian_df["cnt"] >= 16]
    a_hi = utc_day.map(asian_df["asian_high"]).to_numpy(dtype=float)
    a_lo = utc_day.map(asian_df["asian_low"]).to_numpy(dtype=float)

    trig_c_buy = in_bo_window & h1_bull & np.isfinite(a_hi) & (c > a_hi) & (rel_vol >= 1.2)
    trig_c_sell = in_bo_window & h1_bear & np.isfinite(a_lo) & (c < a_lo) & (rel_vol >= 1.2)

    return pd.DataFrame(
        {
            "H1_EMA_PULLBACK_buy": trig_a_buy,
            "H1_EMA_PULLBACK_sell": trig_a_sell,
            "SWEEP_RECLAIM_H1_buy": trig_b_h1_buy,
            "SWEEP_RECLAIM_H1_sell": trig_b_h1_sell,
            "SWEEP_RECLAIM_RAW_buy": trig_b_raw_buy,
            "SWEEP_RECLAIM_RAW_sell": trig_b_raw_sell,
            "ASIAN_RANGE_BO_buy": trig_c_buy,
            "ASIAN_RANGE_BO_sell": trig_c_sell,
        },
        index=state.index,
    )


def _label_trigger_rows(
    state: pd.DataFrame,
    pair: str,
    indices: np.ndarray,
    directions: np.ndarray,
    feat_cols: List[str],
    sl_mult: float,
    tp_mult: float,
    horizon: int,
    fixed_spread_price: Optional[float],
) -> pd.DataFrame:
    if len(indices) == 0:
        return pd.DataFrame()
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
            spreads = np.where(np.isfinite(raw_sp) & (raw_sp > 0), raw_sp, med_sp if med_sp > 0 else default_sp)
        else:
            spreads = np.full(n, default_sp, dtype=float)

    # Compute features only once per direction for the subset of trigger indices
    f_buy_all = build_directional_features(state.iloc[indices], direction=1, feature_columns=feat_cols).to_numpy(dtype=float)
    f_sell_all = build_directional_features(state.iloc[indices], direction=-1, feature_columns=feat_cols).to_numpy(dtype=float)

    rr_win = float(tp_mult / sl_mult)
    m = len(indices)
    targets = np.zeros(m, dtype=np.int8)
    r_outs = np.zeros(m, dtype=np.float32)
    exit_bars = np.zeros(m, dtype=np.int32)
    status_codes = np.empty(m, dtype=object)
    X_mat = np.zeros((m, len(feat_cols)), dtype=float)

    for k in range(m):
        i = int(indices[k])
        d = int(directions[k])
        X_mat[k] = f_buy_all[k] if d == 1 else f_sell_all[k]
        c = closes[i]
        atr = atrs[i]
        sp_i = spreads[i]
        risk = sl_mult * atr
        reward = tp_mult * atr
        end_j = i + horizon

        if d == 1:
            entry = c + sp_i
            sl = entry - risk
            tp = entry + reward
            resolved = False
            for j in range(i + 1, end_j + 1):
                if lows[j] <= sl:
                    targets[k], r_outs[k], exit_bars[k], status_codes[k] = 0, -1.0, j, "LOSS"
                    resolved = True
                    break
                if highs[j] >= tp:
                    targets[k], r_outs[k], exit_bars[k], status_codes[k] = 1, rr_win, j, "WIN"
                    resolved = True
                    break
            if not resolved:
                targets[k], r_outs[k], exit_bars[k], status_codes[k] = 0, float((closes[end_j] - entry) / risk), end_j, "TIMEOUT"
        else:
            entry = c
            sl = entry + risk
            tp = entry - reward
            resolved = False
            for j in range(i + 1, end_j + 1):
                ask_h = highs[j] + spreads[j]
                ask_l = lows[j] + spreads[j]
                if ask_h >= sl:
                    targets[k], r_outs[k], exit_bars[k], status_codes[k] = 0, -1.0, j, "LOSS"
                    resolved = True
                    break
                if ask_l <= tp:
                    targets[k], r_outs[k], exit_bars[k], status_codes[k] = 1, rr_win, j, "WIN"
                    resolved = True
                    break
            if not resolved:
                ask_end = closes[end_j] + spreads[end_j]
                targets[k], r_outs[k], exit_bars[k], status_codes[k] = 0, float((entry - ask_end) / risk), end_j, "TIMEOUT"

    out = pd.DataFrame(X_mat, columns=feat_cols)
    out["datetime"] = pd.to_datetime(dts[indices], utc=True)
    out["exit_datetime"] = pd.to_datetime(dts[exit_bars], utc=True)
    out["pair"] = pair
    out["bar_idx"] = indices.astype(np.int32)
    out["exit_bar_idx"] = exit_bars
    out["direction"] = directions.astype(np.float64)
    out["target"] = targets
    out["r_outcome"] = r_outs
    out["outcome_type"] = status_codes
    out["is_london_ny_overlap"] = overlap[indices]
    return out


def _eval_sim(df: pd.DataFrame, probs: np.ndarray, cut: float, be: float, overlap_only: bool = False) -> Dict[str, Any]:
    r = simulate_strict_non_overlapping(df, probs, cut, overlap_only=overlap_only)
    r["p_value_vs_be"] = round(binom_p_gt_breakeven(r["wins"], r["n"], p0=be), 5) if r["n"] > 0 else 1.0
    r["breakeven_wr_pct"] = round(be * 100.0, 2)
    return r


def _passes_candidate(sim_tb: Dict[str, Any]) -> Tuple[bool, List[str]]:
    reasons = []
    if sim_tb["n"] < 40:
        reasons.append(f"Holdout N={sim_tb['n']} < 40")
    if sim_tb["avg_r"] <= 0.0:
        reasons.append(f"Tier B E[R]={sim_tb['avg_r']:+.4f} <= 0")
    if sim_tb["profit_factor"] < 1.15:
        reasons.append(f"Tier B PF={sim_tb['profit_factor']:.3f} < 1.15")
    return len(reasons) == 0, reasons


def run_trigger_suite(asset_group: str, pairs: List[str]) -> Dict[str, Any]:
    feat_cols = get_time_blind_m15_features(include_direction=True)
    print("\n" + "=" * 104)
    print(f"PHASE 5 TRIGGERS & META-LABELING: {asset_group} | pairs={pairs} | h={HORIZON_BARS}")
    print("=" * 104)

    # Precompute continuous state + causal trigger masks once per pair
    states_by_pair: Dict[str, pd.DataFrame] = {}
    trigs_by_pair: Dict[str, pd.DataFrame] = {}
    all_ts_list = []
    for p in pairs:
        df = _load_mt5_parquet(p, "15m")
        h1 = _load_mt5_parquet(p, "1h")
        h4 = _load_mt5_parquet(p, "4h")
        st = compute_base_market_state(df)
        st = attach_htf_context(st, htf_h1_df=h1, htf_h4_df=h4, timeframe="15m")
        states_by_pair[p] = st
        trigs_by_pair[p] = compute_trigger_signals(st)
        all_ts_list.append(st["datetime"].to_numpy())

    # Exact same 82/18 chronological holdout timestamp convention
    all_uniq_ts = np.sort(np.unique(np.concatenate(all_ts_list)))
    holdout_start_ts = pd.to_datetime(all_uniq_ts[int(len(all_uniq_ts) * 0.82)], utc=True)

    group_results: Dict[str, Any] = {}
    for trig in TRIGGER_NAMES:
        print(f"\n  --- TRIGGER: {trig} ({asset_group}) ---")
        # Collect valid (pair, bar_idx, direction) events (dedup if both buy & sell happen same bar: skip ambiguous)
        events_by_pair: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
        total_events = 0
        for p in pairs:
            st = states_by_pair[p]
            tr = trigs_by_pair[p]
            b_mask = tr[f"{trig}_buy"].to_numpy(dtype=bool)
            s_mask = tr[f"{trig}_sell"].to_numpy(dtype=bool)
            # Exclude warmup & horizon tail & ambiguous dual-direction bars
            valid = np.zeros(len(st), dtype=bool)
            valid[120 : len(st) - HORIZON_BARS - 1] = True
            b_idx = np.where(valid & b_mask & ~s_mask)[0]
            s_idx = np.where(valid & s_mask & ~b_mask)[0]
            idxs = np.concatenate([b_idx, s_idx])
            dirs = np.concatenate([np.ones(len(b_idx), dtype=int), -np.ones(len(s_idx), dtype=int)])
            order = np.argsort(idxs)
            events_by_pair[p] = (idxs[order], dirs[order])
            total_events += len(idxs)

        print(f"    Total causal trigger events across {pairs}: {total_events}")
        trig_res: Dict[str, Any] = {"total_events": total_events, "rr_configs": {}}

        for rrc in RR_CONFIGS:
            sl_m, tp_m, be = rrc["sl_mult"], rrc["tp_mult"], rrc["be"]

            # Build Tier A / B / C event tables
            tier_dfs: Dict[str, pd.DataFrame] = {}
            for tn, tmap in SPREAD_TIERS.items():
                parts = []
                for p in pairs:
                    idxs, dirs = events_by_pair[p]
                    sp_val = None if tmap is None else tmap[p]
                    part = _label_trigger_rows(states_by_pair[p], p, idxs, dirs, feat_cols, sl_m, tp_m, HORIZON_BARS, sp_val)
                    if not part.empty:
                        parts.append(part)
                tier_dfs[tn] = (
                    pd.concat(parts, ignore_index=True).sort_values(["datetime", "pair"]).reset_index(drop=True)
                    if parts else pd.DataFrame()
                )

            # Holdout slice per tier
            hold_by_tier = {
                tn: (df[df["datetime"] >= holdout_start_ts].copy().reset_index(drop=True) if not df.empty else pd.DataFrame())
                for tn, df in tier_dfs.items()
            }

            # 1) Raw trigger baseline (no ML) across Tier A / B / C + Overlap-only
            raw_stats = {}
            ones_len = len(hold_by_tier["Tier_B_Retail"])
            for tn in ("Tier_A_MT5", "Tier_B_Retail", "Tier_C_News"):
                hdf = hold_by_tier[tn]
                raw_stats[tn] = _eval_sim(hdf, np.ones(len(hdf)), 0.5, be)
            raw_stats["Tier_B_OVERLAP_ONLY"] = _eval_sim(hold_by_tier["Tier_B_Retail"], np.ones(ones_len), 0.5, be, overlap_only=True)

            raw_pass, raw_reasons = _passes_candidate(raw_stats["Tier_B_Retail"])
            rb, rc, ov = raw_stats["Tier_B_Retail"], raw_stats["Tier_C_News"], raw_stats["Tier_B_OVERLAP_ONLY"]
            print(
                f"    [{rrc['name']} RAW ] Hold B: N={rb['n']:3d} (W={rb['wins']} L={rb['losses']} T={rb['timeouts']}) "
                f"WR={rb['win_rate']:5.1f}% CI={rb['wilson_ci_95']} p={rb['p_value_vs_be']:.4f} "
                f"E={rb['avg_r']:+.4f}R PF={rb['profit_factor']:.2f} DD={rb['max_dd_r']:.1f}R | "
                f"TierC: E={rc['avg_r']:+.4f}R PF={rc['profit_factor']:.2f} | "
                f"OvlpB: N={ov['n']:2d} E={ov['avg_r']:+.2f}R | "
                f"{'CANDIDATE_SHADOW' if raw_pass else 'REJECTED'}"
            )

            # 2) Meta-labeling on Tier B trigger events only (if total_events >= 80)
            meta_out: Dict[str, Any] = {"ran": False, "status": "SKIPPED", "reasons": ["total_events < 80"]}
            meta_artifact = None
            df_b = tier_dfs["Tier_B_Retail"]
            if total_events >= 80 and not df_b.empty:
                hold_b = hold_by_tier["Tier_B_Retail"]
                min_hold_bar = hold_b.groupby("pair")["bar_idx"].min().to_dict() if not hold_b.empty else {}
                keep_dev = np.zeros(len(df_b), dtype=bool)
                for p, mb in min_hold_bar.items():
                    keep_dev |= (
                        (df_b["pair"].to_numpy() == p)
                        & (df_b["bar_idx"].to_numpy() + HORIZON_BARS < mb)
                        & (df_b["datetime"].to_numpy() < holdout_start_ts)
                    )
                # For pairs with zero holdout events, keep rows strictly < holdout_start_ts
                for p in pairs:
                    if p not in min_hold_bar:
                        keep_dev |= (df_b["pair"].to_numpy() == p) & (df_b["datetime"].to_numpy() < holdout_start_ts)
                dev_b = df_b[keep_dev].copy().reset_index(drop=True)

                if len(dev_b) >= 60 and not hold_b.empty and dev_b["target"].nunique() == 2:
                    if not hold_b.empty:
                        _assert_zero_fold_overlap(
                            dev_b[dev_b["pair"].isin(min_hold_bar.keys())],
                            hold_b,
                            purge_bars=HORIZON_BARS,
                        )
                    dev_ts = np.sort(dev_b["datetime"].unique())
                    fold_bounds = np.linspace(int(len(dev_ts) * 0.30), len(dev_ts), 6, dtype=int)
                    oof_raw_l, oof_y_l, best_iters = [], [], []
                    for f in range(5):
                        vs, ve = dev_ts[fold_bounds[f]], dev_ts[fold_bounds[f + 1] - 1]
                        fv = dev_b[(dev_b["datetime"] >= vs) & (dev_b["datetime"] <= ve)]
                        if fv.empty or fv["target"].nunique() < 2:
                            continue
                        mb_map = fv.groupby("pair")["bar_idx"].min().to_dict()
                        tr_mask = np.zeros(len(dev_b), dtype=bool)
                        for p, mb in mb_map.items():
                            tr_mask |= (
                                (dev_b["pair"].to_numpy() == p)
                                & (dev_b["bar_idx"].to_numpy() + HORIZON_BARS < mb)
                                & (dev_b["datetime"].to_numpy() < vs)
                            )
                        ft = dev_b[tr_mask]
                        if len(ft) < 30 or ft["target"].nunique() < 2:
                            continue
                        clf = make_meta_lgbm()
                        clf.fit(
                            ft[feat_cols].astype(float), ft["target"].astype(int),
                            eval_set=[(fv[feat_cols].astype(float), fv["target"].astype(int))],
                            callbacks=[early_stopping(30, verbose=False)],
                        )
                        oof_raw_l.append(clf.predict_proba(fv[feat_cols].astype(float))[:, 1])
                        oof_y_l.append(fv["target"].to_numpy(dtype=int))
                        best_iters.append(int(clf.best_iteration_ or 40))

                    if oof_raw_l:
                        oof_raw = np.concatenate(oof_raw_l)
                        oof_y = np.concatenate(oof_y_l)
                        cal = _fit_platt_calibrator(oof_raw, oof_y)
                        oof_cal = _apply_platt_calibrator(cal, oof_raw)
                        med_cut = float(np.quantile(oof_cal, 0.50))

                        final_iters = max(20, int(np.median(best_iters))) if best_iters else 40
                        fm = make_meta_lgbm()
                        fm.set_params(n_estimators=final_iters)
                        fm.fit(dev_b[feat_cols].astype(float), dev_b["target"].astype(int))
                        hold_p = _apply_platt_calibrator(cal, fm.predict_proba(hold_b[feat_cols].astype(float))[:, 1])

                        meta_tb = _eval_sim(hold_b, hold_p, med_cut, be)
                        # Align Tier C holdout exact same trigger rows
                        key_cols = ["pair", "bar_idx", "direction"]
                        hold_c = hold_by_tier["Tier_C_News"]
                        mc_merge = hold_b[key_cols].merge(hold_c, on=key_cols, how="left")
                        meta_tc = _eval_sim(mc_merge, hold_p, med_cut, be)
                        m_pass, m_reasons = _passes_candidate(meta_tb)

                        meta_out = {
                            "ran": True,
                            "dev_events": int(len(dev_b)),
                            "oof_median_cutoff": round(med_cut, 5),
                            "hold_prob_std": round(float(np.std(hold_p)), 5),
                            "Tier_B_Retail": meta_tb,
                            "Tier_C_News": meta_tc,
                            "status": "CANDIDATE_SHADOW" if m_pass else "REJECTED",
                            "reasons": m_reasons if not m_pass else ["Passed all CANDIDATE_SHADOW gates"],
                        }
                        print(
                            f"    [{rrc['name']} META] Hold B (top50% cut>={med_cut:.4f}, std={meta_out['hold_prob_std']:.4f}): "
                            f"N={meta_tb['n']:3d} WR={meta_tb['win_rate']:5.1f}% CI={meta_tb['wilson_ci_95']} "
                            f"p={meta_tb['p_value_vs_be']:.4f} E={meta_tb['avg_r']:+.4f}R PF={meta_tb['profit_factor']:.2f} "
                            f"DD={meta_tb['max_dd_r']:.1f}R | TierC: E={meta_tc['avg_r']:+.4f}R PF={meta_tc['profit_factor']:.2f} | "
                            f"{meta_out['status']}"
                        )
                        if m_pass:
                            meta_artifact = {
                                "asset_group": asset_group,
                                "pairs": pairs,
                                "trigger": trig,
                                "rr_config": rrc,
                                "feature_columns": feat_cols,
                                "model": fm,
                                "calibrator": cal,
                                "cutoff": med_cut,
                                "status": "CANDIDATE_SHADOW",
                            }
                    else:
                        meta_out = {"ran": False, "status": "SKIPPED", "reasons": ["Insufficient fold diversity"]}
                else:
                    meta_out = {"ran": False, "status": "SKIPPED", "reasons": [f"dev_events={len(dev_b)} < 60 or single class"]}

            trig_res["rr_configs"][rrc["name"]] = {
                "raw": raw_stats,
                "raw_status": "CANDIDATE_SHADOW" if raw_pass else "REJECTED",
                "raw_reasons": raw_reasons if not raw_pass else ["Passed all CANDIDATE_SHADOW gates"],
                "meta": meta_out,
            }

            if raw_pass or meta_artifact is not None:
                save_key = f"{asset_group}_{trig}_{rrc['name']}"
                if meta_artifact is not None:
                    joblib.dump(meta_artifact, os.path.join(V4_ARTIFACT_DIR, f"{save_key}_meta.pkl"))

        group_results[trig] = trig_res
    return group_results


def main() -> None:
    os.makedirs(V4_ARTIFACT_DIR, exist_ok=True)
    t0 = time.time()
    fx_res = run_trigger_suite("fx_majors_m15", FX_MAJORS)
    xau_res = run_trigger_suite("xauusd_m15", ["XAUUSD"])

    candidates = []
    for grp_name, grp in (("fx_majors_m15", fx_res), ("xauusd_m15", xau_res)):
        for trig_name, td in grp.items():
            for rr_name, rd in td["rr_configs"].items():
                if rd["raw_status"] == "CANDIDATE_SHADOW":
                    tb = rd["raw"]["Tier_B_Retail"]
                    candidates.append({
                        "asset_group": grp_name, "trigger": trig_name, "rr": rr_name, "variant": "RAW",
                        "n": tb["n"], "wr": tb["win_rate"], "avg_r": tb["avg_r"], "pf": tb["profit_factor"],
                    })
                if rd["meta"].get("status") == "CANDIDATE_SHADOW":
                    tb = rd["meta"]["Tier_B_Retail"]
                    candidates.append({
                        "asset_group": grp_name, "trigger": trig_name, "rr": rr_name, "variant": "META",
                        "n": tb["n"], "wr": tb["win_rate"], "avg_r": tb["avg_r"], "pf": tb["profit_factor"],
                    })

    registry = {
        "version": "v4",
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "horizon_bars": HORIZON_BARS,
        "candidate_shadow_count": len(candidates),
        "candidates": candidates,
        "groups": {
            "fx_majors_m15": fx_res,
            "xauusd_m15": xau_res,
        },
        "elapsed_seconds": round(time.time() - t0, 2),
    }
    with open(V4_REGISTRY_PATH, "w", encoding="utf-8") as f:
        json.dump(registry, f, indent=2)

    print("\n" + "=" * 104)
    print(f"PHASE 5 v4 REGISTRY SAVED -> {V4_REGISTRY_PATH} | CANDIDATE_SHADOW count={len(candidates)}")
    for c in candidates:
        print("  CANDIDATE_SHADOW:", c)
    print("=" * 104)


if __name__ == "__main__":
    main()
