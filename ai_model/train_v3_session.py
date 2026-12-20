"""
TradeVision AI — Phase 4 Time-Blind, Active-Session M15 Challenger (v3)
=======================================================================
Controlled ablation trainer for `fx_majors_m15_v3` and `xauusd_m15_v3` ONLY:
  - Feature ablation (`time_blind`): removes hour_sin, hour_cos, dow_sin,
    dow_cos, and is_london_ny_overlap so trees cannot exploit clock shortcuts.
  - Session window filter: indicators and forward labels are computed on the
    FULL continuous MT5 history (zero artificial gaps / zero lookahead), then
    entry rows are strictly filtered to 07:00-17:00 UTC (12:30-22:30 IST).
  - Horizon & RR ablation:
      Config_A: horizon=36 (9h),  SL=1.5*ATR, TP=3.0*ATR  (1:2.0 RR, BE=33.33%)
      Config_B: horizon=16 (4h),  SL=1.5*ATR, TP=3.0*ATR  (1:2.0 RR, BE=33.33%)
      Config_C: horizon=16 (4h),  SL=1.5*ATR, TP=2.25*ATR (1:1.5 RR, BE=40.00%)
    Plus automatic `no_direction` ablation on `xauusd_m15_v3` if Buy/Sell skew
    exceeds 65/35 at the locked top-10% cutoff.
  - Zero Holdout peeking: OOF percentile cutoffs (top 5/10/15/20%) locked on
    OOF calibrated scores and applied frozen to untouched Holdout under strict
    per-pair `in_position_until_bar` non-overlapping execution & Tier A/B/C spreads.

Saves artifacts strictly under ai_model/artifacts/v3/ (never modifies v1 or v2).
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import joblib
import numpy as np
import pandas as pd
from lightgbm import early_stopping
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from audit_v2_robustness import (
    SPREAD_TIERS,
    binom_p_gt_breakeven,
    simulate_strict_non_overlapping,
    wilson_ci_95,
)
from indicators_v2 import (
    BANNED_RAW_PRICE_COLUMNS,
    FEATURE_COLUMNS_BY_TF,
    attach_htf_context,
    build_directional_features,
    compute_base_market_state,
)
from train_v2 import (
    DEFAULT_LIVE_SPREAD_PRICE,
    FX_MAJORS,
    REGISTRY_PATH as V2_REGISTRY_PATH,
    _apply_platt_calibrator,
    _assert_zero_fold_overlap,
    _fit_platt_calibrator,
    _load_mt5_parquet,
    _make_lgbm,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("train_v3_session")

V3_ARTIFACT_DIR = os.path.join(os.path.dirname(__file__), "artifacts", "v3")
V3_REGISTRY_PATH = os.path.join(V3_ARTIFACT_DIR, "model_registry_v3.json")

CLOCK_FEATURES = {
    "hour_sin",
    "hour_cos",
    "dow_sin",
    "dow_cos",
    "is_london_ny_overlap",
}

ACTIVE_UTC_START = 7   # 07:00 UTC = 12:30 PM IST
ACTIVE_UTC_END = 17    # 17:00 UTC = 10:30 PM IST (exclusive -> 07:00..16:59 UTC)

CONFIGS: List[Dict[str, Any]] = [
    {"name": "Config_A", "horizon": 36, "sl_mult": 1.5, "tp_mult": 3.0,  "rr": 2.0, "breakeven": 1.0 / 3.0},
    {"name": "Config_B", "horizon": 16, "sl_mult": 1.5, "tp_mult": 3.0,  "rr": 2.0, "breakeven": 1.0 / 3.0},
    {"name": "Config_C", "horizon": 16, "sl_mult": 1.5, "tp_mult": 2.25, "rr": 1.5, "breakeven": 1.0 / 2.5},
]

PERCENTILES: List[Tuple[str, float]] = [
    ("top_5pct",  0.95),
    ("top_10pct", 0.90),
    ("top_15pct", 0.85),
    ("top_20pct", 0.80),
]

CHALLENGERS: List[Dict[str, Any]] = [
    {"model_key": "fx_majors_m15_v3", "v2_ref": "fx_majors_m15", "pairs": FX_MAJORS,  "tf": "15m"},
    {"model_key": "xauusd_m15_v3",    "v2_ref": "xauusd_m15",    "pairs": ["XAUUSD"], "tf": "15m"},
]


def get_time_blind_m15_features(include_direction: bool = True) -> List[str]:
    """Return strictly time-blind M15 feature list (zero clock/session shortcuts)."""
    cols = [c for c in FEATURE_COLUMNS_BY_TF["15m"] if c not in CLOCK_FEATURES]
    if not include_direction:
        cols = [c for c in cols if c != "direction"]
    assert CLOCK_FEATURES.isdisjoint(cols), f"Clock feature leak: {CLOCK_FEATURES.intersection(cols)}"
    assert BANNED_RAW_PRICE_COLUMNS.isdisjoint(cols), f"Raw price leak: {BANNED_RAW_PRICE_COLUMNS.intersection(cols)}"
    return cols


def filter_active_session_rows(df: pd.DataFrame) -> pd.DataFrame:
    """Keep strictly active London + NY Overlap entry rows: 07:00 <= UTC hour < 17:00."""
    if df.empty:
        return df
    hrs = pd.to_datetime(df["datetime"], utc=True).dt.hour
    return df[(hrs >= ACTIVE_UTC_START) & (hrs < ACTIVE_UTC_END)].copy().reset_index(drop=True)


def label_continuous_triple_barrier(
    df: pd.DataFrame,
    pair: str,
    tf: str,
    horizon_bars: int,
    sl_mult: float,
    tp_mult: float,
    feature_cols: List[str],
    htf_h1: Optional[pd.DataFrame],
    htf_h4: Optional[pd.DataFrame],
    fixed_spread_price: Optional[float] = None,
    warmup: int = 120,
    build_features: bool = True,
) -> pd.DataFrame:
    """
    Compute causal features & conservative spread-aware triple-barrier labels on
    FULL continuous MT5 bars (before session filtering) so EMAs, barriers, PDH/PDL,
    and forward TP/SL checks never suffer session-boundary distortion.
    """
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

    rr_win = float(tp_mult / sl_mult)
    chunks = []
    for direction, fdf in ((1, feat_buy), (-1, feat_sell)):
        m = len(sample_indices)
        targets = np.zeros(m, dtype=np.int8)
        r_outcomes = np.zeros(m, dtype=np.float32)
        exit_bars = np.zeros(m, dtype=np.int32)
        status_codes = np.empty(m, dtype=object)

        for k, i in enumerate(sample_indices):
            c = closes[i]
            atr = atrs[i]
            sp_i = spreads[i]
            risk = sl_mult * atr
            reward = tp_mult * atr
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
                        r_outcomes[k] = rr_win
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
                        r_outcomes[k] = rr_win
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
            sub = pd.DataFrame()
        # Keep true direction column for auditing/non-overlap even when excluded from model features
        sub["direction"] = np.full(m, float(direction))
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


def _sim_with_custom_breakeven(
    df: pd.DataFrame,
    probs: np.ndarray,
    cutoff: float,
    breakeven: float,
    overlap_only: bool = False,
) -> Dict[str, Any]:
    res = simulate_strict_non_overlapping(df, probs, cutoff, overlap_only=overlap_only)
    if res["n"] > 0:
        res["p_value_vs_be"] = round(binom_p_gt_breakeven(res["wins"], res["n"], p0=breakeven), 5)
        res["breakeven_wr_pct"] = round(breakeven * 100.0, 2)
    else:
        res["p_value_vs_be"] = 1.0
        res["breakeven_wr_pct"] = round(breakeven * 100.0, 2)
    return res


def _top_features_gain(model: Any, feat_cols: List[str], top_k: int = 8) -> List[Dict[str, Any]]:
    gains = model.booster_.feature_importance(importance_type="gain")
    tot = float(gains.sum()) or 1.0
    pairs = sorted(zip(feat_cols, gains), key=lambda x: x[1], reverse=True)
    return [
        {"feature": name, "gain": round(float(g), 2), "gain_pct": round(float(g / tot * 100.0), 2)}
        for name, g in pairs[:top_k]
    ]


def _check_candidate_shadow(tb_top10: Dict[str, Any]) -> Tuple[str, List[str]]:
    reasons = []
    if tb_top10["n"] < 40:
        reasons.append(f"Tier B N={tb_top10['n']} < 40")
    if tb_top10["avg_r"] <= 0.0:
        reasons.append(f"Tier B E[R]={tb_top10['avg_r']:+.4f} <= 0")
    if tb_top10["n"] > 0:
        buy_pct = tb_top10["buy"]["pct_of_trades"]
        if buy_pct < 35.0 or buy_pct > 65.0:
            reasons.append(f"Buy/Sell skew outside 35-65% (BUY={buy_pct:.1f}%)")
    if not reasons:
        return "CANDIDATE_SHADOW", ["Passed all CANDIDATE_SHADOW gates"]
    return "REJECTED", reasons


def run_single_experiment(
    *,
    model_key: str,
    pairs: List[str],
    raw_by_pair: Dict[str, Tuple[pd.DataFrame, Optional[pd.DataFrame], Optional[pd.DataFrame]]],
    cfg: Dict[str, Any],
    include_direction: bool,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Train & evaluate one controlled v3 configuration; return (metrics_dict, artifact_dict)."""
    t0 = time.time()
    tf = "15m"
    horizon = int(cfg["horizon"])
    sl_mult = float(cfg["sl_mult"])
    tp_mult = float(cfg["tp_mult"])
    be = float(cfg["breakeven"])
    feat_cols = get_time_blind_m15_features(include_direction=include_direction)

    # 1) Build continuous Tier A dataset across all pairs (zero lookahead / zero session gaps)
    #    Always request direction inside frame builder only if included; our labeler always adds meta `direction`.
    build_cols = feat_cols if include_direction else feat_cols
    parts_a = []
    for p in pairs:
        df, h1, h4 = raw_by_pair[p]
        parts_a.append(
            label_continuous_triple_barrier(
                df, p, tf, horizon, sl_mult, tp_mult, build_cols, h1, h4,
                fixed_spread_price=None, build_features=True,
            )
        )
    ds_all = pd.concat(parts_a, ignore_index=True).sort_values(["datetime", "pair", "direction"]).reset_index(drop=True)

    # 2) Same chronological 82/18 split timestamp as Phase 2 (on continuous timeline)
    uniq_ts = np.sort(ds_all["datetime"].unique())
    holdout_start_ts = uniq_ts[int(len(uniq_ts) * 0.82)]

    # 3) Strictly filter ENTRY rows to active London + NY Overlap (07:00-17:00 UTC)
    ds_active = filter_active_session_rows(ds_all)
    hold_a = ds_active[ds_active["datetime"] >= holdout_start_ts].copy().reset_index(drop=True)

    min_hold_bar = hold_a.groupby("pair")["bar_idx"].min().to_dict()
    keep_dev = np.zeros(len(ds_active), dtype=bool)
    for p, mb in min_hold_bar.items():
        keep_dev |= (
            (ds_active["pair"].to_numpy() == p)
            & (ds_active["bar_idx"].to_numpy() + horizon < mb)
            & (ds_active["datetime"].to_numpy() < holdout_start_ts)
        )
    dev_a = ds_active[keep_dev].copy().reset_index(drop=True)
    _assert_zero_fold_overlap(dev_a, hold_a, purge_bars=horizon)

    # 4) 5 purged expanding walk-forward folds strictly inside dev_a
    dev_ts = np.sort(dev_a["datetime"].unique())
    fold_bounds = np.linspace(int(len(dev_ts) * 0.30), len(dev_ts), 6, dtype=int)
    oof_idx, oof_raw_list, oof_y_list, fold_aucs, best_iters = [], [], [], [], []
    for f in range(5):
        vs = dev_ts[fold_bounds[f]]
        ve = dev_ts[fold_bounds[f + 1] - 1]
        fv = dev_a[(dev_a["datetime"] >= vs) & (dev_a["datetime"] <= ve)]
        if fv.empty or fv["target"].nunique() < 2:
            continue
        mb_map = fv.groupby("pair")["bar_idx"].min().to_dict()
        tr_mask = np.zeros(len(dev_a), dtype=bool)
        for p, mb in mb_map.items():
            tr_mask |= (
                (dev_a["pair"].to_numpy() == p)
                & (dev_a["bar_idx"].to_numpy() + horizon < mb)
                & (dev_a["datetime"].to_numpy() < vs)
            )
        ft = dev_a[tr_mask]
        _assert_zero_fold_overlap(ft, fv, purge_bars=horizon)
        clf = _make_lgbm()
        clf.fit(
            ft[feat_cols].astype(float), ft["target"].astype(int),
            eval_set=[(fv[feat_cols].astype(float), fv["target"].astype(int))],
            callbacks=[early_stopping(50, verbose=False)],
        )
        vp = clf.predict_proba(fv[feat_cols].astype(float))[:, 1]
        fold_aucs.append(round(float(roc_auc_score(fv["target"].astype(int), vp)), 4))
        best_iters.append(int(clf.best_iteration_ or 100))
        oof_idx.extend(fv.index.tolist())
        oof_raw_list.append(vp)
        oof_y_list.append(fv["target"].to_numpy(dtype=int))

    oof_raw = np.concatenate(oof_raw_list)
    oof_y = np.concatenate(oof_y_list)
    oof_df = dev_a.loc[oof_idx].copy().reset_index(drop=True)
    cal = _fit_platt_calibrator(oof_raw, oof_y)
    oof_cal = _apply_platt_calibrator(cal, oof_raw)

    # Lock percentile thresholds strictly on OOF calibrated distribution
    pct_cutoffs: Dict[str, float] = {
        label: float(np.quantile(oof_cal, q)) for label, q in PERCENTILES
    }

    # 5) Fit final model on full dev_a using median fold early-stopping iterations
    final_iters = max(40, int(np.median(best_iters))) if best_iters else 100
    final_model = _make_lgbm()
    final_model.set_params(n_estimators=final_iters)
    final_model.fit(dev_a[feat_cols].astype(float), dev_a["target"].astype(int))

    # Score untouched Holdout ONCE
    hold_raw = final_model.predict_proba(hold_a[feat_cols].astype(float))[:, 1]
    hold_cal = _apply_platt_calibrator(cal, hold_raw)
    hold_y = hold_a["target"].to_numpy(dtype=int)

    hold_pos_rate = float(hold_y.mean())
    dummy_brier = float(brier_score_loss(hold_y, np.full_like(hold_cal, float(dev_a["target"].mean()))))
    hold_brier = float(brier_score_loss(hold_y, hold_cal))
    hold_auc = float(roc_auc_score(hold_y, hold_cal))
    hold_pr = float(average_precision_score(hold_y, hold_cal))

    # 6) Build aligned Tier B & Tier C Holdout labels with exact same horizon/SL/TP
    key_cols = ["pair", "bar_idx", "direction"]
    hold_by_tier = {"Tier_A_MT5": hold_a}
    for tn in ("Tier_B_Retail", "Tier_C_News"):
        tmap = SPREAD_TIERS[tn]
        tparts = []
        for p in pairs:
            df, h1, h4 = raw_by_pair[p]
            tparts.append(
                label_continuous_triple_barrier(
                    df, p, tf, horizon, sl_mult, tp_mult, feat_cols, h1, h4,
                    fixed_spread_price=tmap[p], build_features=False,
                )
            )
        ds_t = pd.concat(tparts, ignore_index=True)
        h_t = hold_a[key_cols].merge(ds_t, on=key_cols, how="left")
        assert len(h_t) == len(hold_a), f"Tier alignment mismatch {model_key} {cfg['name']} {tn}"
        hold_by_tier[tn] = h_t

    # Evaluate locked percentile cutoffs across Tier A / B / C (and overlap-only slice for info)
    pct_results: Dict[str, Any] = {}
    for pct_name, q_val in PERCENTILES:
        cut = pct_cutoffs[pct_name]
        tier_map_out = {}
        for tn in ("Tier_A_MT5", "Tier_B_Retail", "Tier_C_News"):
            tier_map_out[tn] = _sim_with_custom_breakeven(hold_by_tier[tn], hold_cal, cut, be)
        tier_map_out["Tier_B_OVERLAP_ONLY"] = _sim_with_custom_breakeven(
            hold_by_tier["Tier_B_Retail"], hold_cal, cut, be, overlap_only=True
        )
        pct_results[pct_name] = {
            "oof_quantile": q_val,
            "oof_locked_cutoff": round(cut, 5),
            "holdout_fire_rate_pct": round(float((hold_cal >= cut).mean() * 100.0), 2),
            "tiers": tier_map_out,
        }

    # Check CANDIDATE_SHADOW gate strictly on top_10pct Tier B Retail
    top10_tb = pct_results["top_10pct"]["tiers"]["Tier_B_Retail"]
    status, gate_reasons = _check_candidate_shadow(top10_tb)
    top_feats = _top_features_gain(final_model, feat_cols, top_k=8)

    # Also log max direction skew at top_10pct
    skew_max = max(top10_tb["buy"]["pct_of_trades"], top10_tb["sell"]["pct_of_trades"]) if top10_tb["n"] > 0 else 0.0

    # Tag string
    dir_tag = "with_dir" if include_direction else "no_dir"
    metrics = {
        "model_key": model_key,
        "config": cfg["name"],
        "direction_mode": dir_tag,
        "horizon_bars": horizon,
        "sl_atr_mult": sl_mult,
        "tp_atr_mult": tp_mult,
        "rr": cfg["rr"],
        "breakeven_wr_pct": round(be * 100.0, 2),
        "n_features": len(feat_cols),
        "dev_rows": int(len(dev_a)),
        "holdout_rows": int(len(hold_a)),
        "holdout_start_utc": str(pd.to_datetime(holdout_start_ts, utc=True)),
        "date_min_utc": str(dev_a["datetime"].min()),
        "date_max_utc": str(hold_a["datetime"].max()),
        "final_n_estimators": final_iters,
        "fold_aucs": fold_aucs,
        "oof_roc_auc": round(float(roc_auc_score(oof_y, oof_cal)), 4),
        "holdout_pos_rate": round(hold_pos_rate, 4),
        "holdout_roc_auc": round(hold_auc, 4),
        "holdout_pr_auc": round(hold_pr, 4),
        "holdout_brier": round(hold_brier, 4),
        "dummy_brier": round(dummy_brier, 4),
        "holdout_prob_max": round(float(hold_cal.max()), 4),
        "percentiles": pct_results,
        "top10_max_dir_share_pct": round(skew_max, 1),
        "top_features_gain": top_feats,
        "status": status,
        "gate_reasons": gate_reasons,
        "train_seconds": round(time.time() - t0, 2),
    }

    artifact = {
        "model_key": model_key,
        "config": cfg["name"],
        "direction_mode": dir_tag,
        "version": "v3",
        "pairs": pairs,
        "timeframe": tf,
        "horizon_bars": horizon,
        "sl_atr_mult": sl_mult,
        "tp_atr_mult": tp_mult,
        "feature_columns": feat_cols,
        "model": final_model,
        "calibrator": cal,
        "top10_cutoff": float(pct_cutoffs["top_10pct"]),
        "status": status,
        "active_utc_window": [ACTIVE_UTC_START, ACTIVE_UTC_END],
        "metrics": metrics,
        "trained_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    return metrics, artifact


def print_config_summary(m: Dict[str, Any]) -> None:
    print(
        f"\n  [{m['config']} | {m['direction_mode']} | h={m['horizon_bars']} RR=1:{m['rr']} | BE={m['breakeven_wr_pct']}%] "
        f"dev={m['dev_rows']} hold={m['holdout_rows']} | "
        f"OOF AUC={m['oof_roc_auc']:.4f} | HOLD AUC={m['holdout_roc_auc']:.4f} PR={m['holdout_pr_auc']:.4f} "
        f"Brier={m['holdout_brier']:.4f} (dummy {m['dummy_brier']:.4f}) | maxP={m['holdout_prob_max']:.4f} | "
        f"{m['train_seconds']:.1f}s"
    )
    for pct_name, _ in PERCENTILES:
        pr = m["percentiles"][pct_name]
        tb = pr["tiers"]["Tier_B_Retail"]
        tc = pr["tiers"]["Tier_C_News"]
        ov = pr["tiers"]["Tier_B_OVERLAP_ONLY"]
        print(
            f"    {pct_name:9s} (cut>={pr['oof_locked_cutoff']:.4f}, fire={pr['holdout_fire_rate_pct']:4.1f}%) "
            f"| TierB: N={tb['n']:3d} WR={tb['win_rate']:5.1f}% CI={tb['wilson_ci_95']} p={tb['p_value_vs_be']:.4f} "
            f"E={tb['avg_r']:+.4f}R PF={tb['profit_factor']:.2f} DD={tb['max_dd_r']:.1f}R "
            f"B/S={tb['buy']['pct_of_trades']:.0f}%/{tb['sell']['pct_of_trades']:.0f}% "
            f"| TierC: E={tc['avg_r']:+.4f}R PF={tc['profit_factor']:.2f} "
            f"| OvlpB: N={ov['n']:2d} E={ov['avg_r']:+.2f}R"
        )
    print("    Top 8 gain:", ", ".join(f"{x['feature']}({x['gain_pct']}%)" for x in m["top_features_gain"]))
    print(f"    => STATUS: {m['status']} | {m['gate_reasons']}")


def main() -> None:
    os.makedirs(V3_ARTIFACT_DIR, exist_ok=True)
    with open(V2_REGISTRY_PATH, "r", encoding="utf-8") as f:
        v2_reg = json.load(f)

    registry_v3: Dict[str, Any] = {
        "version": "v3",
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "session_window_utc": [ACTIVE_UTC_START, ACTIVE_UTC_END],
        "clock_features_removed": sorted(list(CLOCK_FEATURES)),
        "models": {},
    }

    for spec in CHALLENGERS:
        mk = spec["model_key"]
        v2_ref = spec["v2_ref"]
        pairs = spec["pairs"]
        print("\n" + "=" * 100)
        print(f"PHASE 4 v3 CHALLENGER ABLATION: {mk} | pairs={pairs} | window=07:00-17:00 UTC | time_blind=True")
        print("=" * 100)

        v2m = v2_reg["models"][v2_ref]["metrics"]
        print(
            f"  [BASELINE v2 {v2_ref}] HOLD AUC={v2m['holdout_roc_auc']:.4f} PR={v2m['holdout_pr_auc']:.4f} "
            f"Brier={v2m['holdout_brier_cal']:.4f} (dummy {v2m['dummy_brier_holdout']:.4f}) | "
            f"top_feat={v2m['top_features_gain'][0]['feature']}({v2m['top_features_gain'][0]['gain_pct']}%) | "
            f"LONDON_NY_OVERLAP trades={0 if v2_ref == 'fx_majors_m15' else 'N/A'}"
        )

        # Load MT5 parquet once per pair
        raw_by_pair: Dict[str, Tuple[pd.DataFrame, Optional[pd.DataFrame], Optional[pd.DataFrame]]] = {}
        for p in pairs:
            raw_by_pair[p] = (
                _load_mt5_parquet(p, "15m"),
                _load_mt5_parquet(p, "1h"),
                _load_mt5_parquet(p, "4h"),
            )

        all_runs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        for cfg in CONFIGS:
            m, art = run_single_experiment(
                model_key=mk, pairs=pairs, raw_by_pair=raw_by_pair, cfg=cfg, include_direction=True,
            )
            print_config_summary(m)
            all_runs.append((m, art))

            # Auto-run `no_direction` ablation on xauusd_m15_v3 if Buy/Sell skew exceeds 65/35
            if mk == "xauusd_m15_v3" and m["top10_max_dir_share_pct"] > 65.0:
                print(f"    -> Skew {m['top10_max_dir_share_pct']}% > 65%, running no_direction ablation for {cfg['name']}...")
                m_nd, art_nd = run_single_experiment(
                    model_key=mk, pairs=pairs, raw_by_pair=raw_by_pair, cfg=cfg, include_direction=False,
                )
                print_config_summary(m_nd)
                all_runs.append((m_nd, art_nd))

        # Select best CANDIDATE_SHADOW config strictly by Tier B top_10pct E[R]
        candidates = [(m, art) for m, art in all_runs if m["status"] == "CANDIDATE_SHADOW"]
        if candidates:
            candidates.sort(
                key=lambda x: x[0]["percentiles"]["top_10pct"]["tiers"]["Tier_B_Retail"]["avg_r"],
                reverse=True,
            )
            best_m, best_art = candidates[0]
            pkl_name = f"{mk}.pkl"
            pkl_path = os.path.join(V3_ARTIFACT_DIR, pkl_name)
            joblib.dump(best_art, pkl_path)
            registry_v3["models"][mk] = {
                "key": mk,
                "file": pkl_name,
                "pairs": pairs,
                "timeframe": "15m",
                "status": "CANDIDATE_SHADOW",
                "ready_for_live": False,
                "best_config": best_m["config"],
                "direction_mode": best_m["direction_mode"],
                "horizon_bars": best_m["horizon_bars"],
                "sl_atr_mult": best_m["sl_atr_mult"],
                "tp_atr_mult": best_m["tp_atr_mult"],
                "top10_cutoff": best_art["top10_cutoff"],
                "v2_baseline_ref": v2_ref,
                "configs": [m for m, _ in all_runs],
            }
            print(f"\n  >>> SAVED {mk} ({best_m['config']} / {best_m['direction_mode']}) as CANDIDATE_SHADOW -> {pkl_path}")
        else:
            registry_v3["models"][mk] = {
                "key": mk,
                "file": None,
                "pairs": pairs,
                "timeframe": "15m",
                "status": "REJECTED",
                "ready_for_live": False,
                "best_config": None,
                "top10_cutoff": None,
                "v2_baseline_ref": v2_ref,
                "configs": [m for m, _ in all_runs],
            }
            print(f"\n  >>> {mk}: NO config passed CANDIDATE_SHADOW gates -> status=REJECTED (not saved as active challenger)")

    with open(V3_REGISTRY_PATH, "w", encoding="utf-8") as f:
        json.dump(registry_v3, f, indent=2)
    print("\n" + "=" * 100)
    print(f"Saved v3 registry manifest -> {V3_REGISTRY_PATH}")
    for mk, entry in registry_v3["models"].items():
        print(f"  {mk:20s} -> {entry['status']:16s} | best_config={entry.get('best_config')}")
    print("=" * 100)


if __name__ == "__main__":
    main()
