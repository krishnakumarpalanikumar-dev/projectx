"""
TradeVision AI — Phase 5 Pure Conditional-Direction Diagnostic (v4)
===================================================================
Tests whether the 28 time-blind M15 features carry ANY real directional edge
once volatility / timeout confounding is completely removed:
  - Symmetric 1:1 barrier: SL = 1.5*ATR, TP = 1.5*ATR, horizon = 36 bars
  - Tier B retail spread deducted, conservative SL-before-TP
  - Drops ALL unresolved TIMEOUT rows from training, OOF, and Holdout eval
    so the target is strictly P(TP | TP or SL) (base rate ~48-50%)
  - Evaluates both 07:00-17:00 UTC (active) and 13:00-17:00 UTC (overlap-only)
    slices for `fx_majors_m15` and `xauusd_m15`.

Saves JSON strictly under ai_model/artifacts/v4/direction_diag_v4.json.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier, early_stopping
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from audit_v2_robustness import SPREAD_TIERS
from train_v2 import (
    FX_MAJORS,
    _apply_platt_calibrator,
    _assert_zero_fold_overlap,
    _fit_platt_calibrator,
    _load_mt5_parquet,
)
from train_v3_session import (
    get_time_blind_m15_features,
    label_continuous_triple_barrier,
)

V4_ARTIFACT_DIR = os.path.join(os.path.dirname(__file__), "artifacts", "v4")
DIAG_OUT_PATH = os.path.join(V4_ARTIFACT_DIR, "direction_diag_v4.json")


def make_diag_lgbm() -> LGBMClassifier:
    return LGBMClassifier(
        objective="binary",
        learning_rate=0.02,
        n_estimators=1200,
        max_depth=3,
        num_leaves=7,
        min_child_samples=250,
        subsample=0.7,
        subsample_freq=1,
        colsample_bytree=0.7,
        reg_alpha=2.0,
        reg_lambda=20.0,
        random_state=42,
        n_jobs=4,
        verbose=-1,
    )


def drop_timeouts_strict(df: pd.DataFrame) -> Tuple[pd.DataFrame, int]:
    """Keep strictly decisive WIN/LOSS barrier hits; return (decisive_df, dropped_count)."""
    before = len(df)
    decisive = df[df["outcome_type"].isin(["WIN", "LOSS"])].copy().reset_index(drop=True)
    return decisive, before - len(decisive)


def run_diagnostic_slice(
    *,
    label: str,
    ds_all: pd.DataFrame,
    feat_cols: List[str],
    holdout_start_ts: Any,
    utc_start: int,
    utc_end: int,
    horizon: int = 36,
) -> Dict[str, Any]:
    t0 = time.time()
    hrs = pd.to_datetime(ds_all["datetime"], utc=True).dt.hour
    ds_win = ds_all[(hrs >= utc_start) & (hrs < utc_end)].copy()
    raw_window_rows = int(len(ds_win))
    decisive, dropped_timeouts = drop_timeouts_strict(ds_win)

    hold_df = decisive[decisive["datetime"] >= holdout_start_ts].copy().reset_index(drop=True)
    min_hold_bar = hold_df.groupby("pair")["bar_idx"].min().to_dict()
    keep_dev = np.zeros(len(decisive), dtype=bool)
    for p, mb in min_hold_bar.items():
        keep_dev |= (
            (decisive["pair"].to_numpy() == p)
            & (decisive["bar_idx"].to_numpy() + horizon < mb)
            & (decisive["datetime"].to_numpy() < holdout_start_ts)
        )
    dev_df = decisive[keep_dev].copy().reset_index(drop=True)
    _assert_zero_fold_overlap(dev_df, hold_df, purge_bars=horizon)

    dev_ts = np.sort(dev_df["datetime"].unique())
    fold_bounds = np.linspace(int(len(dev_ts) * 0.30), len(dev_ts), 6, dtype=int)
    oof_raw_list, oof_y_list, fold_aucs, best_iters = [], [], [], []
    for f in range(5):
        vs = dev_ts[fold_bounds[f]]
        ve = dev_ts[fold_bounds[f + 1] - 1]
        fv = dev_df[(dev_df["datetime"] >= vs) & (dev_df["datetime"] <= ve)]
        if fv.empty or fv["target"].nunique() < 2:
            continue
        mb_map = fv.groupby("pair")["bar_idx"].min().to_dict()
        tr_mask = np.zeros(len(dev_df), dtype=bool)
        for p, mb in mb_map.items():
            tr_mask |= (
                (dev_df["pair"].to_numpy() == p)
                & (dev_df["bar_idx"].to_numpy() + horizon < mb)
                & (dev_df["datetime"].to_numpy() < vs)
            )
        ft = dev_df[tr_mask]
        if len(ft) < 500 or ft["target"].nunique() < 2:
            continue
        _assert_zero_fold_overlap(ft, fv, purge_bars=horizon)
        clf = make_diag_lgbm()
        clf.fit(
            ft[feat_cols].astype(float), ft["target"].astype(int),
            eval_set=[(fv[feat_cols].astype(float), fv["target"].astype(int))],
            callbacks=[early_stopping(50, verbose=False)],
        )
        vp = clf.predict_proba(fv[feat_cols].astype(float))[:, 1]
        fold_aucs.append(round(float(roc_auc_score(fv["target"].astype(int), vp)), 4))
        best_iters.append(int(clf.best_iteration_ or 60))
        oof_raw_list.append(vp)
        oof_y_list.append(fv["target"].to_numpy(dtype=int))

    oof_raw = np.concatenate(oof_raw_list)
    oof_y = np.concatenate(oof_y_list)
    cal = _fit_platt_calibrator(oof_raw, oof_y)
    oof_cal = _apply_platt_calibrator(cal, oof_raw)

    final_iters = max(20, int(np.median(best_iters))) if best_iters else 60
    final_model = make_diag_lgbm()
    final_model.set_params(n_estimators=final_iters)
    final_model.fit(dev_df[feat_cols].astype(float), dev_df["target"].astype(int))

    hold_raw = final_model.predict_proba(hold_df[feat_cols].astype(float))[:, 1]
    hold_cal = _apply_platt_calibrator(cal, hold_raw)
    hold_y = hold_df["target"].to_numpy(dtype=int)

    dummy_p = float(dev_df["target"].mean())
    hold_brier = float(brier_score_loss(hold_y, hold_cal))
    dummy_brier = float(brier_score_loss(hold_y, np.full_like(hold_cal, dummy_p)))

    gains = final_model.booster_.feature_importance(importance_type="gain")
    tot_gain = float(gains.sum()) or 1.0
    feat_ranked = sorted(
        [(name, float(g), float(g / tot_gain * 100.0)) for name, g in zip(feat_cols, gains)],
        key=lambda x: x[1],
        reverse=True,
    )
    atr_rank_info = next(
        ({"rank": idx + 1, "gain_pct": round(pct, 2)} for idx, (nm, _, pct) in enumerate(feat_ranked) if nm == "atr_ratio_14_100"),
        {"rank": None, "gain_pct": 0.0},
    )

    out = {
        "slice": label,
        "utc_window": [utc_start, utc_end],
        "raw_window_rows": raw_window_rows,
        "dropped_timeouts": dropped_timeouts,
        "timeout_pct": round(dropped_timeouts / max(1, raw_window_rows) * 100.0, 2),
        "decisive_dev_rows": int(len(dev_df)),
        "decisive_holdout_rows": int(len(hold_df)),
        "dev_pos_rate": round(float(dev_df["target"].mean()), 4),
        "holdout_pos_rate": round(float(hold_y.mean()), 4),
        "final_n_estimators": final_iters,
        "fold_aucs": fold_aucs,
        "oof_roc_auc": round(float(roc_auc_score(oof_y, oof_cal)), 4),
        "holdout_roc_auc": round(float(roc_auc_score(hold_y, hold_cal)), 4),
        "holdout_pr_auc": round(float(average_precision_score(hold_y, hold_cal)), 4),
        "holdout_brier": round(hold_brier, 4),
        "dummy_brier": round(dummy_brier, 4),
        "brier_delta_vs_dummy": round(hold_brier - dummy_brier, 5),
        "atr_ratio_14_100_rank": atr_rank_info,
        "top_5_features_gain": [
            {"feature": nm, "gain": round(g, 2), "gain_pct": round(pct, 2)}
            for nm, g, pct in feat_ranked[:5]
        ],
        "seconds": round(time.time() - t0, 2),
    }

    print(
        f"  [{label:26s}] decisive dev={out['decisive_dev_rows']:6d} hold={out['decisive_holdout_rows']:5d} "
        f"(dropped TO={dropped_timeouts} / {out['timeout_pct']}%) | base={out['holdout_pos_rate']:.4f} | "
        f"OOF AUC={out['oof_roc_auc']:.4f} | HOLD AUC={out['holdout_roc_auc']:.4f} (vs 0.500) | "
        f"Brier={out['holdout_brier']:.4f} (dummy {out['dummy_brier']:.4f}, d={out['brier_delta_vs_dummy']:+.5f}) | "
        f"atr_ratio rank=#{atr_rank_info['rank']} ({atr_rank_info['gain_pct']}%)"
    )
    print(
        "    Top 5 gain:",
        ", ".join(f"{x['feature']}({x['gain_pct']}%)" for x in out["top_5_features_gain"]),
    )
    return out


def main() -> None:
    os.makedirs(V4_ARTIFACT_DIR, exist_ok=True)
    feat_cols = get_time_blind_m15_features(include_direction=True)
    tier_b = SPREAD_TIERS["Tier_B_Retail"]
    horizon = 36

    specs = [
        ("fx_majors_m15", FX_MAJORS),
        ("xauusd_m15", ["XAUUSD"]),
    ]

    results: List[Dict[str, Any]] = []
    for name, pairs in specs:
        print("\n" + "=" * 96)
        print(f"PURE 1:1 CONDITIONAL-DIRECTION DIAGNOSTIC: {name} | SL=1.5*ATR TP=1.5*ATR h=36 | Tier B spread | Timeouts DROPPED")
        print("=" * 96)
        parts = []
        for p in pairs:
            df = _load_mt5_parquet(p, "15m")
            h1 = _load_mt5_parquet(p, "1h")
            h4 = _load_mt5_parquet(p, "4h")
            parts.append(
                label_continuous_triple_barrier(
                    df, p, "15m", horizon, 1.5, 1.5, feat_cols, h1, h4,
                    fixed_spread_price=tier_b[p], build_features=True,
                )
            )
        ds_all = pd.concat(parts, ignore_index=True).sort_values(["datetime", "pair", "direction"]).reset_index(drop=True)
        uniq_ts = np.sort(ds_all["datetime"].unique())
        holdout_start_ts = uniq_ts[int(len(uniq_ts) * 0.82)]

        results.append(
            run_diagnostic_slice(
                label=f"{name}_07_17UTC",
                ds_all=ds_all, feat_cols=feat_cols, holdout_start_ts=holdout_start_ts,
                utc_start=7, utc_end=17, horizon=horizon,
            )
        )
        results.append(
            run_diagnostic_slice(
                label=f"{name}_13_17UTC_OVLP",
                ds_all=ds_all, feat_cols=feat_cols, holdout_start_ts=holdout_start_ts,
                utc_start=13, utc_end=17, horizon=horizon,
            )
        )

    payload = {
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "barrier": {"sl_atr_mult": 1.5, "tp_atr_mult": 1.5, "horizon_bars": horizon, "spread_tier": "Tier_B_Retail"},
        "n_features": len(feat_cols),
        "feature_columns": feat_cols,
        "results": results,
    }
    with open(DIAG_OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    print(f"\nSaved Phase 5 conditional-direction diagnostic -> {DIAG_OUT_PATH}")


if __name__ == "__main__":
    main()
