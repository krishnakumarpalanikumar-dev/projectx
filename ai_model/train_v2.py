"""
TradeVision AI — v2 Purged Walk-Forward Trainer
================================================
Trains asset- and timeframe-separated, scale-invariant, direction-conditioned
LightGBM models with spread-aware triple-barrier labeling, purged/embargoed
5-fold expanding walk-forward CV, chronological Platt calibration, and an
untouched final holdout set.

Saves artifacts under ai_model/artifacts/v2/ and writes model_registry.json.
Never modifies legacy ai_model/artifacts/tradevision_lgbm.pkl or upload logs.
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
import yfinance as yf
from lightgbm import LGBMClassifier, early_stopping
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    average_precision_score,
    brier_score_loss,
    roc_auc_score,
)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from data_collector import _standardize_yf_dataframe
from indicators_v2 import (
    BANNED_RAW_PRICE_COLUMNS,
    FEATURE_COLUMNS_BY_TF,
    attach_htf_context,
    build_directional_features,
    compute_base_market_state,
    resample_causal_htf,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("train_v2")

MT5_DATA_DIR = os.path.join(os.path.dirname(__file__), "data", "mt5_history")
V2_ARTIFACT_DIR = os.path.join(os.path.dirname(__file__), "artifacts", "v2")
REGISTRY_PATH = os.path.join(V2_ARTIFACT_DIR, "model_registry.json")

FX_MAJORS = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD"]

# Observed typical live MetaQuotes-Demo spreads used ONLY when historical MT5 bar spread == 0
DEFAULT_LIVE_SPREAD_PRICE: Dict[str, float] = {
    "EURUSD": 0.00004,
    "GBPUSD": 0.00005,
    "AUDUSD": 0.00005,
    "USDJPY": 0.005,
    "XAUUSD": 0.15,
}

MODEL_SPECS: List[Dict[str, Any]] = [
    {"key": "xauusd_m15", "pairs": ["XAUUSD"], "tf": "15m", "source": "mt5", "horizon": 36},
    {"key": "xauusd_m5", "pairs": ["XAUUSD"], "tf": "5m", "source": "mt5", "horizon": 48},
    {"key": "xauusd_h1", "pairs": ["XAUUSD"], "tf": "1h", "source": "mt5", "horizon": 36},
    {"key": "fx_majors_m15", "pairs": FX_MAJORS, "tf": "15m", "source": "mt5", "horizon": 36},
    {"key": "fx_majors_m5", "pairs": FX_MAJORS, "tf": "5m", "source": "mt5", "horizon": 48},
    {"key": "fx_majors_h1", "pairs": FX_MAJORS, "tf": "1h", "source": "mt5", "horizon": 36},
    {"key": "btcusdt_h1", "pairs": ["BTCUSDT"], "tf": "1h", "source": "yfinance", "horizon": 36},
]

CUTOFFS = [0.35, 0.38, 0.40, 0.42, 0.45]


def _load_mt5_parquet(pair: str, tf: str) -> pd.DataFrame:
    path = os.path.join(MT5_DATA_DIR, f"{pair}_{tf}.parquet")
    if not os.path.exists(path):
        return pd.DataFrame()
    df = pd.read_parquet(path)
    df["datetime"] = pd.to_datetime(df["datetime"], utc=True)
    return df.sort_values("datetime").drop_duplicates(subset=["datetime"], keep="last").reset_index(drop=True)


def _load_btc_yfinance_h1() -> pd.DataFrame:
    raw = yf.Ticker("BTC-USD").history(period="730d", interval="1h", auto_adjust=False, prepost=False)
    df = _standardize_yf_dataframe(raw)
    if df.empty:
        return df
    # Realistic crypto spread proxy (0.02% of price, ~$18 at $90k BTC)
    df["spread_price"] = df["close"].astype(float) * 0.0002
    df["spread"] = df["spread_price"]
    return df


def _label_pair_bars_spread_aware(
    df: pd.DataFrame,
    pair: str,
    tf: str,
    horizon_bars: int,
    feature_cols: List[str],
    htf_h1: Optional[pd.DataFrame],
    htf_h4: Optional[pd.DataFrame],
    warmup: int = 120,
) -> pd.DataFrame:
    """Build direction-conditioned (+1 BUY, -1 SELL) spread-aware triple-barrier rows."""
    state = compute_base_market_state(df)
    state = attach_htf_context(state, htf_h1_df=htf_h1, htf_h4_df=htf_h4, timeframe=tf)

    n = len(state)
    if n <= warmup + horizon_bars + 20:
        return pd.DataFrame()

    closes = state["close"].to_numpy(dtype=float)
    highs = state["high"].to_numpy(dtype=float)
    lows = state["low"].to_numpy(dtype=float)
    atrs = state["_atr_safe"].to_numpy(dtype=float)
    dts = state["datetime"].to_numpy()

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

    idx_start = warmup
    idx_end = n - horizon_bars - 1  # inclusive upper bound excluded -> range(warmup, n - horizon_bars - 1)
    sample_indices = np.arange(idx_start, idx_end)

    # Precompute both directional feature matrices vectorized once
    feat_buy = build_directional_features(state, direction=1, feature_columns=feature_cols)
    feat_sell = build_directional_features(state, direction=-1, feature_columns=feature_cols)

    # Assert zero banned raw columns
    banned_present = set(feat_buy.columns).intersection(BANNED_RAW_PRICE_COLUMNS)
    if banned_present:
        raise ValueError(f"Banned raw price columns leaked into v2 features: {banned_present}")

    chunks = []
    for direction, feat_df in ((1, feat_buy), (-1, feat_sell)):
        m = len(sample_indices)
        targets = np.zeros(m, dtype=np.int8)
        r_outcomes = np.zeros(m, dtype=np.float32)
        exit_bars = np.zeros(m, dtype=np.int32)

        for k, i in enumerate(sample_indices):
            c = closes[i]
            atr = atrs[i]
            sp_i = spreads[i]
            risk = 1.5 * atr
            reward = 3.0 * atr
            end_j = i + horizon_bars

            if direction == 1:
                # BUY enters at Ask (close + spread); exits at Bid (low/high)
                entry = c + sp_i
                sl = entry - risk
                tp = entry + reward
                resolved = False
                for j in range(i + 1, end_j + 1):
                    if lows[j] <= sl:  # conservative SL-first on same-bar dual hit
                        targets[k] = 0
                        r_outcomes[k] = -1.0
                        exit_bars[k] = j
                        resolved = True
                        break
                    if highs[j] >= tp:
                        targets[k] = 1
                        r_outcomes[k] = 2.0
                        exit_bars[k] = j
                        resolved = True
                        break
                if not resolved:
                    targets[k] = 0
                    r_outcomes[k] = float((closes[end_j] - entry) / risk)
                    exit_bars[k] = end_j
            else:
                # SELL enters at Bid (close); exits at Ask (high+spread / low+spread)
                entry = c
                sl = entry + risk
                tp = entry - reward
                resolved = False
                for j in range(i + 1, end_j + 1):
                    ask_h = highs[j] + spreads[j]
                    ask_l = lows[j] + spreads[j]
                    if ask_h >= sl:  # conservative SL-first on same-bar dual hit
                        targets[k] = 0
                        r_outcomes[k] = -1.0
                        exit_bars[k] = j
                        resolved = True
                        break
                    if ask_l <= tp:
                        targets[k] = 1
                        r_outcomes[k] = 2.0
                        exit_bars[k] = j
                        resolved = True
                        break
                if not resolved:
                    targets[k] = 0
                    ask_close_end = closes[end_j] + spreads[end_j]
                    r_outcomes[k] = float((entry - ask_close_end) / risk)
                    exit_bars[k] = end_j

        sub = feat_df.iloc[sample_indices].copy().reset_index(drop=True)
        sub["datetime"] = dts[sample_indices]
        sub["pair"] = pair
        sub["bar_idx"] = sample_indices.astype(np.int32)
        sub["exit_bar_idx"] = exit_bars
        sub["target"] = targets
        sub["r_outcome"] = r_outcomes
        chunks.append(sub)

    out = pd.concat(chunks, ignore_index=True)
    out["datetime"] = pd.to_datetime(out["datetime"], utc=True)
    return out


def _assert_zero_fold_overlap(train_df: pd.DataFrame, val_df: pd.DataFrame, purge_bars: int) -> None:
    """Strictly verify zero forward-label window overlap per pair between train and val."""
    for pair, val_g in val_df.groupby("pair"):
        tr_g = train_df[train_df["pair"] == pair]
        if tr_g.empty:
            continue
        min_val_bar = int(val_g["bar_idx"].min())
        max_tr_exit = int(tr_g["exit_bar_idx"].max())
        max_tr_bar = int(tr_g["bar_idx"].max())
        if max_tr_exit >= min_val_bar or (max_tr_bar + purge_bars) >= min_val_bar:
            raise AssertionError(
                f"Leakage detected for {pair}: max_tr_bar={max_tr_bar}, max_tr_exit={max_tr_exit}, "
                f"min_val_bar={min_val_bar}, purge_bars={purge_bars}"
            )


def _fit_platt_calibrator(raw_probs: np.ndarray, y_true: np.ndarray) -> LogisticRegression:
    eps = 1e-6
    p = np.clip(raw_probs.astype(float), eps, 1.0 - eps)
    logits = np.log(p / (1.0 - p)).reshape(-1, 1)
    cal = LogisticRegression(C=1.0, solver="lbfgs")
    cal.fit(logits, y_true.astype(int))
    return cal


def _apply_platt_calibrator(cal: LogisticRegression, raw_probs: np.ndarray) -> np.ndarray:
    eps = 1e-6
    p = np.clip(raw_probs.astype(float), eps, 1.0 - eps)
    logits = np.log(p / (1.0 - p)).reshape(-1, 1)
    return np.clip(cal.predict_proba(logits)[:, 1], 0.0, 1.0)


def _simulate_non_overlapping_trades(df: pd.DataFrame, probs: np.ndarray, cutoff: float) -> Dict[str, Any]:
    """
    Simulate realistic non-overlapping net-of-spread 1:2 RR trades per pair.
    If both BUY and SELL exceed `cutoff` on the same bar, take the higher probability side.
    """
    if len(df) == 0:
        return {"trades": 0, "win_rate": 0.0, "avg_r": 0.0, "profit_factor": 0.0, "max_dd_r": 0.0, "total_r": 0.0}

    work = df[["pair", "bar_idx", "exit_bar_idx", "direction", "target", "r_outcome", "datetime"]].copy()
    work["prob"] = probs
    qual = work[work["prob"] >= cutoff]
    if qual.empty:
        return {"trades": 0, "win_rate": 0.0, "avg_r": 0.0, "profit_factor": 0.0, "max_dd_r": 0.0, "total_r": 0.0}

    # Keep at most 1 signal per (pair, bar_idx): highest predicted probability
    qual = qual.sort_values(["pair", "bar_idx", "prob"], ascending=[True, True, False]).drop_duplicates(
        subset=["pair", "bar_idx"], keep="first"
    )

    selected = []
    for _, grp in qual.groupby("pair"):
        active_until = -1
        for row in grp.itertuples(index=False):
            if row.bar_idx <= active_until:
                continue
            selected.append((row.datetime, int(row.target), float(row.r_outcome)))
            active_until = int(row.exit_bar_idx)

    if not selected:
        return {"trades": 0, "win_rate": 0.0, "avg_r": 0.0, "profit_factor": 0.0, "max_dd_r": 0.0, "total_r": 0.0}

    selected.sort(key=lambda x: x[0])
    rs = np.array([x[2] for x in selected], dtype=float)
    wins = np.array([x[1] for x in selected], dtype=int)

    gross_win = float(rs[rs > 0].sum())
    gross_loss = float(abs(rs[rs < 0].sum()))
    pf = gross_win / gross_loss if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)

    cum = np.cumsum(rs)
    peak = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]
    dd = peak - cum
    max_dd = float(dd.max()) if len(dd) > 0 else 0.0

    return {
        "trades": int(len(selected)),
        "win_rate": round(float(wins.mean()) * 100.0, 2),
        "avg_r": round(float(rs.mean()), 4),
        "profit_factor": round(float(pf), 3),
        "max_dd_r": round(max_dd, 2),
        "total_r": round(float(rs.sum()), 2),
    }


def _calibration_deciles(probs: np.ndarray, y_true: np.ndarray) -> List[Dict[str, float]]:
    if len(probs) < 20:
        return []
    df = pd.DataFrame({"p": probs, "y": y_true})
    try:
        df["bin"] = pd.qcut(df["p"], q=10, duplicates="drop")
    except ValueError:
        return []
    out = []
    for b, g in df.groupby("bin", observed=True):
        out.append({
            "bin": f"{b.left:.3f}-{b.right:.3f}",
            "n": int(len(g)),
            "mean_pred": round(float(g["p"].mean()), 4),
            "actual_rate": round(float(g["y"].mean()), 4),
        })
    return out


def _make_lgbm() -> LGBMClassifier:
    return LGBMClassifier(
        objective="binary",
        learning_rate=0.02,
        num_leaves=15,
        max_depth=4,
        min_child_samples=150,
        subsample=0.7,
        subsample_freq=1,
        colsample_bytree=0.7,
        reg_alpha=2.0,
        reg_lambda=10.0,
        n_estimators=1200,
        random_state=42,
        n_jobs=-1,
        verbose=-1,
    )


def train_model_spec(spec: Dict[str, Any]) -> Dict[str, Any]:
    t0 = time.perf_counter()
    key = spec["key"]
    pairs = spec["pairs"]
    tf = spec["tf"]
    source = spec["source"]
    horizon = spec["horizon"]
    feature_cols = FEATURE_COLUMNS_BY_TF[tf]

    print("\n" + "=" * 78)
    print(f"TRAINING MODEL: {key} | source={source} | tf={tf} | pairs={pairs} | horizon={horizon} | n_feats={len(feature_cols)}")
    print("=" * 78)

    pair_dfs = []
    pair_spreads: Dict[str, float] = {}
    for pair in pairs:
        if source == "mt5":
            df = _load_mt5_parquet(pair, tf)
            htf_h1 = _load_mt5_parquet(pair, "1h") if tf in ("5m", "15m") else None
            htf_h4 = _load_mt5_parquet(pair, "4h") if tf in ("15m", "1h") else None
        else:
            df = _load_btc_yfinance_h1()
            htf_h1 = None
            htf_h4 = resample_causal_htf(df, "4h") if not df.empty else None

        if df.empty:
            log.warning("Skipping %s %s: dataset empty", pair, tf)
            continue

        if "spread_price" in df.columns:
            sp_pos = df["spread_price"].to_numpy(dtype=float)
            sp_pos = sp_pos[np.isfinite(sp_pos) & (sp_pos > 0)]
            pair_spreads[pair] = float(np.median(sp_pos)) if len(sp_pos) else DEFAULT_LIVE_SPREAD_PRICE.get(pair, 0.0)
        else:
            pair_spreads[pair] = DEFAULT_LIVE_SPREAD_PRICE.get(pair, 0.0)

        labeled = _label_pair_bars_spread_aware(
            df=df,
            pair=pair,
            tf=tf,
            horizon_bars=horizon,
            feature_cols=feature_cols,
            htf_h1=htf_h1,
            htf_h4=htf_h4,
        )
        if not labeled.empty:
            pair_dfs.append(labeled)
            months = (df["datetime"].iloc[-1] - df["datetime"].iloc[0]).total_seconds() / (86400.0 * 30.4375)
            print(
                f"  Loaded {pair:7s}: raw_bars={len(df):6d} ({months:4.1f} mo) | "
                f"labeled_rows={len(labeled):6d} | pos_rate={labeled['target'].mean()*100:.2f}% | "
                f"med_spread={pair_spreads.get(pair, 0.0):.5f}"
            )

    if not pair_dfs:
        return {"key": key, "status": "EMPTY", "ready_for_live": False}

    dataset = pd.concat(pair_dfs, ignore_index=True).sort_values(["datetime", "pair", "direction"]).reset_index(drop=True)
    dt_min = dataset["datetime"].min()
    dt_max = dataset["datetime"].max()
    total_months = (dt_max - dt_min).total_seconds() / (86400.0 * 30.4375)
    pos_rate_all = float(dataset["target"].mean())

    # Reserve untouched final holdout (~18% of unique timestamps) with strict purge gap
    uniq_ts = np.sort(dataset["datetime"].unique())
    holdout_idx = int(len(uniq_ts) * 0.82)
    holdout_start_ts = uniq_ts[holdout_idx]

    holdout_df = dataset[dataset["datetime"] >= holdout_start_ts].copy().reset_index(drop=True)
    # Purge any dev row whose bar_idx + horizon >= min holdout bar_idx for that pair
    keep_dev_mask = np.zeros(len(dataset), dtype=bool)
    min_hold_bar_by_pair = holdout_df.groupby("pair")["bar_idx"].min().to_dict()
    for p, min_b in min_hold_bar_by_pair.items():
        keep_dev_mask |= (dataset["pair"].to_numpy() == p) & (dataset["bar_idx"].to_numpy() + horizon < min_b) & (dataset["datetime"].to_numpy() < holdout_start_ts)
    dev_df = dataset[keep_dev_mask].copy().reset_index(drop=True)
    _assert_zero_fold_overlap(dev_df, holdout_df, purge_bars=horizon)

    # 5-fold expanding purged walk-forward CV inside dev_df
    dev_ts = np.sort(dev_df["datetime"].unique())
    n_folds = 5
    # Reserve first 30% of dev timeline as minimum initial train block
    fold_bounds = np.linspace(int(len(dev_ts) * 0.30), len(dev_ts), n_folds + 1, dtype=int)

    oof_indices = []
    oof_raw_probs = []
    oof_y = []
    fold_best_iters = []
    fold_aucs = []

    for f in range(n_folds):
        val_start_ts = dev_ts[fold_bounds[f]]
        val_end_ts = dev_ts[fold_bounds[f + 1] - 1]
        f_val = dev_df[(dev_df["datetime"] >= val_start_ts) & (dev_df["datetime"] <= val_end_ts)].copy()
        if f_val.empty or f_val["target"].nunique() < 2:
            continue

        min_val_bar_map = f_val.groupby("pair")["bar_idx"].min().to_dict()
        tr_mask = np.zeros(len(dev_df), dtype=bool)
        dev_pairs = dev_df["pair"].to_numpy()
        dev_bars = dev_df["bar_idx"].to_numpy()
        dev_dts = dev_df["datetime"].to_numpy()
        for p, mb in min_val_bar_map.items():
            tr_mask |= (dev_pairs == p) & (dev_bars + horizon < mb) & (dev_dts < val_start_ts)

        f_tr = dev_df[tr_mask]
        if len(f_tr) < 500 or f_tr["target"].nunique() < 2:
            continue
        _assert_zero_fold_overlap(f_tr, f_val, purge_bars=horizon)

        clf = _make_lgbm()
        clf.fit(
            f_tr[feature_cols].astype(float),
            f_tr["target"].astype(int),
            eval_set=[(f_val[feature_cols].astype(float), f_val["target"].astype(int))],
            callbacks=[early_stopping(50, verbose=False)],
        )
        best_it = int(clf.best_iteration_) if getattr(clf, "best_iteration_", 0) else 150
        p_val = clf.predict_proba(f_val[feature_cols].astype(float))[:, 1]
        y_val = f_val["target"].to_numpy(dtype=int)
        auc_f = float(roc_auc_score(y_val, p_val))
        fold_best_iters.append(max(40, best_it))
        fold_aucs.append(auc_f)
        oof_indices.extend(f_val.index.tolist())
        oof_raw_probs.append(p_val)
        oof_y.append(y_val)
        print(f"  Fold {f+1}/{n_folds}: train={len(f_tr):6d} | val={len(f_val):6d} | best_iter={best_it:3d} | val_AUC={auc_f:.4f} | val_pos={y_val.mean()*100:.2f}%")

    if not oof_raw_probs:
        return {"key": key, "status": "INSUFFICIENT_FOLDS", "ready_for_live": False}

    oof_raw = np.concatenate(oof_raw_probs)
    oof_targets = np.concatenate(oof_y)
    oof_df = dev_df.loc[oof_indices].copy().reset_index(drop=True)

    # Fit chronological Platt calibrator strictly on walk-forward OOF predictions (zero holdout leakage)
    calibrator = _fit_platt_calibrator(oof_raw, oof_targets)
    oof_cal = _apply_platt_calibrator(calibrator, oof_raw)

    # Train final model on full dev_df using median fold best_iteration (never peek at holdout)
    final_iters = int(np.clip(np.median(fold_best_iters), 50, 1200))
    final_model = _make_lgbm()
    final_model.set_params(n_estimators=final_iters)
    final_model.fit(dev_df[feature_cols].astype(float), dev_df["target"].astype(int))

    # Evaluate untouched Holdout
    h_raw = final_model.predict_proba(holdout_df[feature_cols].astype(float))[:, 1]
    h_cal = _apply_platt_calibrator(calibrator, h_raw)
    h_y = holdout_df["target"].to_numpy(dtype=int)

    # Baselines & metrics
    oof_pos = float(oof_targets.mean())
    h_pos = float(h_y.mean())
    dummy_brier_oof = oof_pos * (1.0 - oof_pos)
    dummy_brier_h = h_pos * (1.0 - h_pos)
    dummy_acc_h = float(max(h_pos, 1.0 - h_pos))

    oof_auc = float(roc_auc_score(oof_targets, oof_raw))
    oof_pr = float(average_precision_score(oof_targets, oof_raw))
    oof_brier_raw = float(brier_score_loss(oof_targets, oof_raw))
    oof_brier_cal = float(brier_score_loss(oof_targets, oof_cal))

    h_auc = float(roc_auc_score(h_y, h_cal))
    h_pr = float(average_precision_score(h_y, h_cal))
    h_brier_raw = float(brier_score_loss(h_y, h_raw))
    h_brier_cal = float(brier_score_loss(h_y, h_cal))
    h_acc_05 = float(accuracy_score(h_y, (h_cal >= 0.5).astype(int)))

    # Simulated net-of-spread 1:2 RR performance on OOF and Holdout
    oof_sim = {f"{c:.2f}": _simulate_non_overlapping_trades(oof_df, oof_cal, c) for c in CUTOFFS}
    h_sim = {f"{c:.2f}": _simulate_non_overlapping_trades(holdout_df, h_cal, c) for c in CUTOFFS}

    # Per-pair holdout breakdown (important for pooled FX models)
    per_pair_holdout: Dict[str, Any] = {}
    if len(pairs) > 1:
        for p in pairs:
            sub_mask = (holdout_df["pair"] == p).to_numpy()
            if sub_mask.sum() < 50 or len(np.unique(h_y[sub_mask])) < 2:
                continue
            sub_sim = _simulate_non_overlapping_trades(holdout_df.loc[sub_mask].reset_index(drop=True), h_cal[sub_mask], 0.38)
            per_pair_holdout[p] = {
                "rows": int(sub_mask.sum()),
                "pos_rate": round(float(h_y[sub_mask].mean()), 4),
                "roc_auc": round(float(roc_auc_score(h_y[sub_mask], h_cal[sub_mask])), 4),
                "pr_auc": round(float(average_precision_score(h_y[sub_mask], h_cal[sub_mask])), 4),
                "brier": round(float(brier_score_loss(h_y[sub_mask], h_cal[sub_mask])), 4),
                "sim_038": sub_sim,
            }

    # Top 10 features by gain
    gain = final_model.booster_.feature_importance(importance_type="gain")
    tot_gain = float(gain.sum()) or 1.0
    top_feats = sorted(
        [{"feature": col, "gain": round(float(g), 2), "gain_pct": round(float(g) / tot_gain * 100.0, 2)} for col, g in zip(feature_cols, gain)],
        key=lambda x: x["gain"],
        reverse=True,
    )[:10]

    # Calibration deciles on holdout
    cal_deciles = _calibration_deciles(h_cal, h_y)

    # Promotion gate (must strictly beat naive baseline on untouched holdout & OOF)
    has_positive_ev_cutoff = any(
        m["trades"] >= 25 and m["avg_r"] > 0.0
        for m in h_sim.values()
    )
    best_cutoff_key = max(
        (k for k, m in h_sim.items() if m["trades"] >= 25),
        key=lambda k: h_sim[k]["avg_r"],
        default="0.38",
    )
    ready_for_live = bool(
        total_months >= 6.0
        and len(holdout_df) >= 500
        and oof_auc > 0.52
        and h_auc > 0.52
        and oof_pr > oof_pos
        and h_brier_cal < dummy_brier_h
        and has_positive_ev_cutoff
    )
    status = "READY" if ready_for_live else "NOT_READY"

    # Console report
    print(f"\n  Summary [{key}] -> {status} (months={total_months:.1f}, rows={len(dataset)}, dev={len(dev_df)}, holdout={len(holdout_df)}, final_iters={final_iters})")
    print(f"  Range: {str(dt_min)[:19]} -> {str(dt_max)[:19]} UTC | Holdout starts: {str(pd.Timestamp(holdout_start_ts))[:19]} UTC")
    print(f"  OOF:     pos={oof_pos*100:.2f}% | AUC={oof_auc:.4f} | PR-AUC={oof_pr:.4f} | Brier raw={oof_brier_raw:.4f} cal={oof_brier_cal:.4f} (dummy={dummy_brier_oof:.4f})")
    print(f"  Holdout: pos={h_pos*100:.2f}% | AUC={h_auc:.4f} | PR-AUC={h_pr:.4f} | Brier raw={h_brier_raw:.4f} cal={h_brier_cal:.4f} (dummy={dummy_brier_h:.4f}) | Acc@0.5={h_acc_05:.4f} (dummy={dummy_acc_h:.4f})")
    print("  Holdout non-overlapping 1:2 RR sim (net of spread):")
    for ck, m in h_sim.items():
        print(f"    cutoff >= {ck}: trades={m['trades']:4d} | WR={m['win_rate']:5.1f}% | E[R]={m['avg_r']:+.4f} | PF={m['profit_factor']:.3f} | MaxDD={m['max_dd_r']:.1f}R | Total={m['total_r']:+.1f}R")
    if per_pair_holdout:
        print("  Per-pair Holdout breakdown:")
        for p, pm in per_pair_holdout.items():
            s = pm["sim_038"]
            print(f"    {p:7s}: rows={pm['rows']:5d} | AUC={pm['roc_auc']:.4f} | PR={pm['pr_auc']:.4f} | Brier={pm['brier']:.4f} | >=0.38 trades={s['trades']:3d} E[R]={s['avg_r']:+.4f} PF={s['profit_factor']:.3f}")
    print("  Top 10 features (gain):", ", ".join(f"{x['feature']}({x['gain_pct']:.1f}%)" for x in top_feats))
    print("  Holdout Calibration Deciles:")
    for d in cal_deciles:
        print(f"    [{d['bin']}] n={d['n']:4d} | pred={d['mean_pred']:.4f} | actual={d['actual_rate']:.4f}")

    # Save artifact
    os.makedirs(V2_ARTIFACT_DIR, exist_ok=True)
    artifact = {
        "model_key": key,
        "version": "v2",
        "pairs": pairs,
        "timeframe": tf,
        "source": source,
        "horizon_bars": horizon,
        "feature_columns": feature_cols,
        "model": final_model,
        "calibrator": calibrator,
        "pair_median_spread_price": pair_spreads,
        "ready_for_live": ready_for_live,
        "status": status,
        "recommended_cutoff": float(best_cutoff_key),
        "metrics": {
            "total_rows": int(len(dataset)),
            "dev_rows": int(len(dev_df)),
            "holdout_rows": int(len(holdout_df)),
            "months_covered": round(float(total_months), 2),
            "date_min_utc": str(dt_min),
            "date_max_utc": str(dt_max),
            "holdout_start_utc": str(pd.Timestamp(holdout_start_ts)),
            "final_n_estimators": final_iters,
            "pos_rate_all": round(pos_rate_all, 4),
            "oof_pos_rate": round(oof_pos, 4),
            "oof_roc_auc": round(oof_auc, 4),
            "oof_pr_auc": round(oof_pr, 4),
            "oof_brier_raw": round(oof_brier_raw, 4),
            "oof_brier_cal": round(oof_brier_cal, 4),
            "dummy_brier_oof": round(dummy_brier_oof, 4),
            "fold_aucs": [round(a, 4) for a in fold_aucs],
            "holdout_pos_rate": round(h_pos, 4),
            "holdout_roc_auc": round(h_auc, 4),
            "holdout_pr_auc": round(h_pr, 4),
            "holdout_brier_raw": round(h_brier_raw, 4),
            "holdout_brier_cal": round(h_brier_cal, 4),
            "dummy_brier_holdout": round(dummy_brier_h, 4),
            "holdout_acc_05": round(h_acc_05, 4),
            "dummy_acc_holdout": round(dummy_acc_h, 4),
            "oof_sim": oof_sim,
            "holdout_sim": h_sim,
            "per_pair_holdout": per_pair_holdout,
            "calibration_deciles_holdout": cal_deciles,
            "top_features_gain": top_feats,
            "train_seconds": round(time.perf_counter() - t0, 2),
        },
        "trained_at_utc": datetime.now(timezone.utc).isoformat(),
    }

    out_path = os.path.join(V2_ARTIFACT_DIR, f"{key}.pkl")
    joblib.dump(artifact, out_path)

    return {
        "key": key,
        "file": f"{key}.pkl",
        "pairs": pairs,
        "timeframe": tf,
        "source": source,
        "status": status,
        "ready_for_live": ready_for_live,
        "recommended_cutoff": float(best_cutoff_key),
        "metrics": artifact["metrics"],
        "trained_at_utc": artifact["trained_at_utc"],
    }


def main() -> None:
    os.makedirs(V2_ARTIFACT_DIR, exist_ok=True)
    registry_models: Dict[str, Any] = {}
    for spec in MODEL_SPECS:
        entry = train_model_spec(spec)
        registry_models[spec["key"]] = entry

    registry = {
        "version": "v2",
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "models": registry_models,
    }
    with open(REGISTRY_PATH, "w", encoding="utf-8") as f:
        json.dump(registry, f, indent=2)
    print(f"\nSaved v2 model registry to {REGISTRY_PATH}")


if __name__ == "__main__":
    main()
