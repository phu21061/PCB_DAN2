"""Causal signal transforms and LOSO Ablation Study (E0..E8 + Proxy Probing) for Dataset V1."""

from __future__ import annotations

import argparse
import json
import pickle
from pathlib import Path
import time
from typing import Any, Dict, List, Tuple

import numpy as np
from scipy.signal import butter, sosfilt, sosfilt_zi

from .dataset_v1 import (
    ACC_COLS,
    ALL_6_COLS,
    GYR_COLS,
    LOSO_FOLDS,
    load_segment_signal_resampled,
    load_verified_segments,
    slice_windows,
)
from .features import extract_tabular_features, get_tabular_feature_names
from .models import build_random_forest
from .run_baseline import _compute_breakdowns, _compute_metrics, _predict_1d_cnn, _train_1d_cnn

import torch

MAG_ONLY_COLS: Tuple[str, ...] = ("a_mag", "g_mag")
EIGHT_COLS: Tuple[str, ...] = ALL_6_COLS + MAG_ONLY_COLS

EPS_ACC_G = 0.05
EPS_GYR_DPS = 5.0

ABLATION_CONFIGS: List[Dict[str, str]] = [
    {"id": "E0", "name": "Baseline (6-axis raw/Z-score)"},
    {"id": "E1", "name": "Window zero-mean per axis"},
    {"id": "E2", "name": "Causal HPF Butterworth 0.5 Hz"},
    {"id": "E3", "name": "Window group-RMS norm (ACC/GYR)"},
    {"id": "E4", "name": "Magnitude only (||a||, ||w||)"},
    {"id": "E5", "name": "6-axis + 2 magnitudes (8ch)"},
    {"id": "E6", "name": "ACC only (3-axis)"},
    {"id": "E7", "name": "GYR only (3-axis)"},
    {"id": "E8", "name": "Window zero-mean + group-RMS norm"},
]


def apply_causal_highpass_05hz(sig: np.ndarray, fs: float = 200.0) -> np.ndarray:
    """
    Apply causal 2nd-order Butterworth high-pass filter (fc=0.5 Hz) per segment.
    Initializes steady-state zi scaled by sample 0 (feasible on MCU) so session boundaries
    stay strictly independent and future samples never leak backward.
    """
    if len(sig) == 0:
        return sig.astype(np.float32, copy=True)
    sos = butter(2, 0.5, btype="highpass", fs=fs, output="sos")
    zi_base = sosfilt_zi(sos)  # shape (n_sections, 2)
    out = np.empty_like(sig, dtype=np.float64)
    for c in range(sig.shape[1]):
        zi_c = zi_base * float(sig[0, c])
        y_c, _ = sosfilt(sos, sig[:, c].astype(np.float64), zi=zi_c)
        out[:, c] = y_c
    return out.astype(np.float32)


def transform_window_group_rms(
    wins: np.ndarray,
    zero_mean: bool = False,
    eps_acc: float = EPS_ACC_G,
    eps_gyr: float = EPS_GYR_DPS,
) -> np.ndarray:
    """
    Normalize ACC (cols 0:3) and GYR (cols 3:6) independently per window using group RMS,
    with noise-floor guards so near-zero/static segments are never division-blown.
    """
    out = wins.astype(np.float32, copy=True)
    if zero_mean:
        out = out - np.mean(out, axis=1, keepdims=True)
    acc = out[:, :, :3]
    gyr = out[:, :, 3:6]
    acc_rms = np.sqrt(np.mean(np.sum(acc * acc, axis=2), axis=1, keepdims=True))[:, :, None]
    gyr_rms = np.sqrt(np.mean(np.sum(gyr * gyr, axis=2), axis=1, keepdims=True))[:, :, None]
    acc_scale = np.maximum(acc_rms, eps_acc)
    gyr_scale = np.maximum(gyr_rms, eps_gyr)
    out[:, :, :3] = acc / acc_scale
    out[:, :, 3:6] = gyr / gyr_scale
    return out


def _transform_segment_and_windows(
    sig_6: np.ndarray,
    label: int,
    exp_id: str,
    window_s: float,
    hz: float = 200.0,
) -> Tuple[np.ndarray, np.ndarray, Tuple[str, ...]]:
    """Produce (X_windows, y_windows, channel_names) for ablation experiment E0..E8."""
    if exp_id == "E2":
        sig_use = apply_causal_highpass_05hz(sig_6, fs=hz)
        ch = ALL_6_COLS
    elif exp_id == "E4":
        a_m = np.sqrt(np.sum(sig_6[:, :3] ** 2, axis=1, keepdims=True))
        g_m = np.sqrt(np.sum(sig_6[:, 3:6] ** 2, axis=1, keepdims=True))
        sig_use = np.concatenate([a_m, g_m], axis=1).astype(np.float32)
        ch = MAG_ONLY_COLS
    elif exp_id == "E5":
        a_m = np.sqrt(np.sum(sig_6[:, :3] ** 2, axis=1, keepdims=True))
        g_m = np.sqrt(np.sum(sig_6[:, 3:6] ** 2, axis=1, keepdims=True))
        sig_use = np.concatenate([sig_6, a_m, g_m], axis=1).astype(np.float32)
        ch = EIGHT_COLS
    elif exp_id == "E6":
        sig_use = sig_6[:, :3]
        ch = ACC_COLS
    elif exp_id == "E7":
        sig_use = sig_6[:, 3:6]
        ch = GYR_COLS
    else:
        sig_use = sig_6
        ch = ALL_6_COLS

    Xw, yw = slice_windows(sig_use, label=label, window_s=window_s, hz=hz, overlap=0.5)
    if len(Xw) == 0:
        return Xw, yw, ch

    if exp_id == "E1":
        Xw = Xw - np.mean(Xw, axis=1, keepdims=True)
    elif exp_id == "E3":
        Xw = transform_window_group_rms(Xw, zero_mean=False)
    elif exp_id == "E8":
        Xw = transform_window_group_rms(Xw, zero_mean=True)
    return Xw.astype(np.float32), yw, ch


def _build_ablation_fold(
    segments: List[Dict[str, Any]],
    raw_sig_cache: Dict[str, np.ndarray],
    train_subs: List[str],
    test_sub: str,
    exp_id: str,
    window_s: float,
    hz: float = 200.0,
) -> Dict[str, Any]:
    assert test_sub not in train_subs
    X_tr_l, y_tr_l, tr_m = [], [], []
    X_te_l, y_te_l, te_m = [], [], []
    ch_names: Tuple[str, ...] = ALL_6_COLS

    for seg in segments:
        pid = seg["participant"]
        if pid not in train_subs and pid != test_sub:
            continue
        Xw, yw, ch_names = _transform_segment_and_windows(
            raw_sig_cache[seg["trial"]], seg["label"], exp_id=exp_id, window_s=window_s, hz=hz
        )
        if len(Xw) == 0:
            continue
        meta_row = (seg["trial"], pid, seg["label_str"], seg.get("speed_kmh"))
        if pid in train_subs:
            X_tr_l.append(Xw)
            y_tr_l.append(yw)
            tr_m.extend([meta_row] * len(Xw))
        else:
            X_te_l.append(Xw)
            y_te_l.append(yw)
            te_m.extend([meta_row] * len(Xw))

    X_train_raw = np.concatenate(X_tr_l, axis=0)
    y_train = np.concatenate(y_tr_l, axis=0)
    X_test_raw = np.concatenate(X_te_l, axis=0)
    y_test = np.concatenate(y_te_l, axis=0)

    mean = X_train_raw.mean(axis=(0, 1), keepdims=True)
    std = np.maximum(1e-6, X_train_raw.std(axis=(0, 1), keepdims=True))
    X_train = ((X_train_raw - mean) / std).astype(np.float32)
    X_test = ((X_test_raw - mean) / std).astype(np.float32)

    return {
        "X_train_raw": X_train_raw,
        "X_test_raw": X_test_raw,
        "X_train": X_train,
        "y_train": y_train,
        "X_test": X_test,
        "y_test": y_test,
        "train_meta": tr_m,
        "test_meta": te_m,
        "channels": ch_names,
    }


def _extract_rf_features(X_win: np.ndarray, fs: float, channels: Tuple[str, ...]) -> Tuple[np.ndarray, List[str]]:
    # For E4 (2 magnitudes) or E5 (6-axis + 2 magnitudes), compute per-column features cleanly without duplicating a_mag/g_mag
    if channels == MAG_ONLY_COLS or channels == EIGHT_COLS:
        # extract_tabular_features on ALL_6_COLS already appends a_mag and g_mag in exact matching order
        if channels == EIGHT_COLS:
            return extract_tabular_features(X_win[:, :, :6], fs=fs, channels=ALL_6_COLS), get_tabular_feature_names(ALL_6_COLS)
        # MAG_ONLY_COLS -> pass dummy single-channel tuple so no acc/gyr pair detection runs
        from .features import FEAT_SUFFIXES, _window_channel_features
        feats = []
        for w in X_win:
            row: List[float] = []
            for c_i in range(2):
                row.extend(_window_channel_features(w[:, c_i], fs=fs))
            feats.append(row)
        names = [f"{c}_{s}" for c in MAG_ONLY_COLS for s in FEAT_SUFFIXES]
        return np.asarray(feats, dtype=np.float32), names
    return extract_tabular_features(X_win, fs=fs, channels=channels), get_tabular_feature_names(channels)


def _summarize_folds(folds: List[Dict[str, Any]], is_cnn: bool = False) -> Dict[str, Any]:
    f1s = [f["f1_mean"] if is_cnn else f["macro_f1"] for f in folds]
    accs = [f["acc_mean"] if is_cnn else f["accuracy"] for f in folds]
    bals = [f["bal_acc_mean"] if is_cnn else f["balanced_accuracy"] for f in folds]
    by_subj = {f["test_subject"]: round(float(f["f1_mean"] if is_cnn else f["macro_f1"]), 4) for f in folds}

    if is_cnn:
        raw_runs = [r for f in folds for r in f["seed_runs"]]
        h_rec = float(np.mean([r["heel_recall"] for r in raw_runs]))
        f_rec = float(np.mean([r["forefoot_recall"] for r in raw_runs]))
        sess_ok = sum(r["session_correct_vote"] for r in raw_runs)
        sess_tot = sum(r["session_total"] for r in raw_runs)
        cm = np.sum([np.array(r["confusion_matrix"]) for r in raw_runs], axis=0)
        extra = {
            "params": raw_runs[0]["params"],
            "fp32_kb": raw_runs[0]["fp32_kb"],
            "int8_est_kb": raw_runs[0]["int8_est_kb"],
            "macs": raw_runs[0]["macs"],
            "f1_std_all_runs": round(float(np.std([r["macro_f1"] for r in raw_runs])), 4),
        }
    else:
        h_rec = float(np.mean([f["heel_recall"] for f in folds]))
        f_rec = float(np.mean([f["forefoot_recall"] for f in folds]))
        sess_ok = sum(f["session_correct_vote"] for f in folds)
        sess_tot = sum(f["session_total"] for f in folds)
        cm = np.sum([np.array(f["confusion_matrix"]) for f in folds], axis=0)
        extra = {"model_kb": round(float(np.mean([f["model_kb"] for f in folds])), 2)}

    # Also compute pooled macro F1 for transparency check
    tot_w = float(cm.sum())
    pooled_acc = float((cm[0, 0] + cm[1, 1]) / tot_w)

    return {
        "acc_mean": round(float(np.mean(accs)), 4),
        "acc_std": round(float(np.std(accs)), 4),
        "bal_acc_mean": round(float(np.mean(bals)), 4),
        "bal_acc_std": round(float(np.std(bals)), 4),
        "f1_mean": round(float(np.mean(f1s)), 4),
        "f1_std": round(float(np.std(f1s)), 4),
        "min_f1": round(float(min(f1s)), 4),
        "f1_by_subject": by_subj,
        "heel_rec_mean": round(h_rec, 4),
        "ff_rec_mean": round(f_rec, 4),
        "session_correct": int(sess_ok),
        "session_total": int(sess_tot),
        "session_acc": round(sess_ok / max(1, sess_tot), 4),
        "pooled_acc": round(pooled_acc, 4),
        "confusion_matrix": cm.tolist(),
        **extra,
    }


def run_ablation_suite(
    dataset_root: Path,
    rf_seed: int = 42,
    cnn_seeds: Tuple[int, ...] = (42, 101, 2026),
    epochs: int = 30,
    out_path: Path | None = None,
) -> Dict[str, Any]:
    torch.set_num_threads(4)
    segments = load_verified_segments(dataset_root, include_holdout=False)
    assert len(segments) == 12
    assert all(s["dataset_split_role"] == "TRAIN_CANDIDATE_LOSO" for s in segments)

    raw_sig_cache: Dict[str, np.ndarray] = {
        s["trial"]: load_segment_signal_resampled(dataset_root, s, target_hz=200.0, channels=ALL_6_COLS)
        for s in segments
    }

    ablation_runs: List[Dict[str, Any]] = []
    # Cache RF 1s feature matrices for E0 to run proxy control subsets cleanly
    e0_rf_cache: Dict[str, Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, List[Any], List[str]]] = {}

    for cfg in ABLATION_CONFIGS:
        exp_id = cfg["id"]
        rf_folds: List[Dict[str, Any]] = []
        cnn_folds_agg: List[Dict[str, Any]] = []
        rf_imp_acc = None
        feat_names: List[str] = []

        for fold_name, train_subs, test_sub in LOSO_FOLDS:
            # --- 1) RF: 200 Hz, window = 1.0 s ---
            b_rf = _build_ablation_fold(segments, raw_sig_cache, train_subs, test_sub, exp_id, window_s=1.0, hz=200.0)
            t0 = time.perf_counter()
            F_tr, feat_names = _extract_rf_features(b_rf["X_train_raw"], fs=200.0, channels=b_rf["channels"])
            F_te, _ = _extract_rf_features(b_rf["X_test_raw"], fs=200.0, channels=b_rf["channels"])
            if exp_id == "E0":
                e0_rf_cache[test_sub] = (F_tr, b_rf["y_train"], F_te, b_rf["y_test"], b_rf["test_meta"], feat_names)

            rf = build_random_forest(seed=rf_seed)
            rf.fit(F_tr, b_rf["y_train"])
            rf_t = time.perf_counter() - t0
            if rf_imp_acc is None:
                rf_imp_acc = rf.feature_importances_.astype(np.float64)
            else:
                rf_imp_acc += rf.feature_importances_
            rf_probs = rf.predict_proba(F_te)[:, 1]
            rf_pred = (rf_probs >= 0.5).astype(np.int64)
            rf_m = _compute_metrics(b_rf["y_test"], rf_pred)
            rf_bd = _compute_breakdowns(b_rf["y_test"], rf_pred, rf_probs, b_rf["test_meta"])
            rf_kb = len(pickle.dumps(rf)) / 1024.0
            rf_folds.append({"fold": fold_name, "test_subject": test_sub, **rf_m, **rf_bd, "model_kb": round(rf_kb, 1), "train_s": round(rf_t, 2)})

            # --- 2) 1D-CNN: 200 Hz, window = 2.0 s, 3 seeds ---
            b_cnn = _build_ablation_fold(segments, raw_sig_cache, train_subs, test_sub, exp_id, window_s=2.0, hz=200.0)
            seed_runs: List[Dict[str, Any]] = []
            for cseed in cnn_seeds:
                model, device, n_params, fp32_kb, int8_kb, macs, ctime = _train_1d_cnn(
                    b_cnn["X_train"], b_cnn["y_train"], seed=cseed, epochs=epochs
                )
                cpred, cprobs = _predict_1d_cnn(model, device, b_cnn["X_test"])
                cm = _compute_metrics(b_cnn["y_test"], cpred)
                cbd = _compute_breakdowns(b_cnn["y_test"], cpred, cprobs, b_cnn["test_meta"])
                seed_runs.append({
                    "fold": fold_name,
                    "test_subject": test_sub,
                    "seed": cseed,
                    **cm,
                    **cbd,
                    "params": n_params,
                    "fp32_kb": fp32_kb,
                    "int8_est_kb": int8_kb,
                    "macs": macs,
                    "train_s": ctime,
                })
            cnn_folds_agg.append({
                "fold": fold_name,
                "test_subject": test_sub,
                "acc_mean": round(float(np.mean([r["accuracy"] for r in seed_runs])), 4),
                "acc_std": round(float(np.std([r["accuracy"] for r in seed_runs])), 4),
                "bal_acc_mean": round(float(np.mean([r["balanced_accuracy"] for r in seed_runs])), 4),
                "bal_acc_std": round(float(np.std([r["balanced_accuracy"] for r in seed_runs])), 4),
                "f1_mean": round(float(np.mean([r["macro_f1"] for r in seed_runs])), 4),
                "f1_std": round(float(np.std([r["macro_f1"] for r in seed_runs])), 4),
                "seed_runs": seed_runs,
            })

        avg_imp = rf_imp_acc / len(LOSO_FOLDS)
        top_idx = np.argsort(avg_imp)[::-1][:8]
        rf_sum = _summarize_folds(rf_folds, is_cnn=False)
        cnn_sum = _summarize_folds(cnn_folds_agg, is_cnn=True)
        ablation_runs.append({
            "id": exp_id,
            "name": cfg["name"],
            "n_channels": len(b_cnn["channels"]),
            "rf_summary": rf_sum,
            "rf_top_features": [{"feature": feat_names[int(i)], "importance": round(float(avg_imp[int(i)]), 4)} for i in top_idx],
            "rf_folds": rf_folds,
            "cnn_summary": cnn_sum,
            "cnn_folds": cnn_folds_agg,
        })
        print(
            f"[{exp_id}] RF F1={rf_sum['f1_mean']:.4f} min={rf_sum['min_f1']:.4f} ({rf_sum['f1_by_subject']}) | "
            f"CNN F1={cnn_sum['f1_mean']:.4f} min={cnn_sum['min_f1']:.4f} ({cnn_sum['f1_by_subject']})",
            flush=True,
        )

    # --- Compute deltas vs E0 ---
    e0_rf_f1 = ablation_runs[0]["rf_summary"]["f1_mean"]
    e0_cnn_f1 = ablation_runs[0]["cnn_summary"]["f1_mean"]
    for run in ablation_runs:
        run["rf_summary"]["delta_f1_vs_e0"] = round(run["rf_summary"]["f1_mean"] - e0_rf_f1, 4)
        run["cnn_summary"]["delta_f1_vs_e0"] = round(run["cnn_summary"]["f1_mean"] - e0_cnn_f1, 4)

    # --- Proxy Probing Controls (RF 200Hz W=1s on E0 subsets) ---
    all_names = e0_rf_cache["P01"][5]
    proxy_defs = {
        "P_POSTURE": [i for i, n in enumerate(all_names) if n in {"ax_mean", "ay_mean", "az_mean", "gx_mean", "gy_mean", "gz_mean"}],
        "P_AMPLITUDE": [i for i, n in enumerate(all_names) if n.endswith(("_std", "_rms", "_p2p"))],
        "P_CADENCE": [i for i, n in enumerate(all_names) if n.endswith(("_zcr", "_dom_freq", "_b1", "_b2"))],
    }
    proxy_defs["P_PROXY_ALL"] = sorted(set(proxy_defs["P_POSTURE"] + proxy_defs["P_AMPLITUDE"] + proxy_defs["P_CADENCE"]))

    proxy_runs: List[Dict[str, Any]] = []
    for p_id, col_idx in proxy_defs.items():
        p_folds: List[Dict[str, Any]] = []
        for fold_name, _, test_sub in LOSO_FOLDS:
            F_tr, y_tr, F_te, y_te, te_meta, _ = e0_rf_cache[test_sub]
            rf = build_random_forest(seed=rf_seed)
            rf.fit(F_tr[:, col_idx], y_tr)
            probs = rf.predict_proba(F_te[:, col_idx])[:, 1]
            pred = (probs >= 0.5).astype(np.int64)
            m = _compute_metrics(y_te, pred)
            bd = _compute_breakdowns(y_te, pred, probs, te_meta)
            p_folds.append({"fold": fold_name, "test_subject": test_sub, **m, **bd, "model_kb": 0.0})
        p_sum = _summarize_folds(p_folds, is_cnn=False)
        p_sum["delta_f1_vs_e0"] = round(p_sum["f1_mean"] - e0_rf_f1, 4)
        proxy_runs.append({"id": p_id, "n_features": len(col_idx), "rf_summary": p_sum, "rf_folds": p_folds})
        print(f"[{p_id} ({len(col_idx)} feats)] RF F1={p_sum['f1_mean']:.4f} min={p_sum['min_f1']:.4f} ({p_sum['f1_by_subject']})", flush=True)

    results = {
        "rf_config": "200Hz_W1s_overlap50",
        "cnn_config": "200Hz_W2s_overlap50",
        "cnn_seeds": list(cnn_seeds),
        "epochs": epochs,
        "ablation": ablation_runs,
        "proxy_controls": proxy_runs,
    }
    if out_path is not None:
        out_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
    return results


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="watch_clock LOSO Ablation Study E0..E8")
    p.add_argument("--dataset-root", type=Path, default=Path("dataset"))
    p.add_argument("--out", type=Path, default=Path("dataset/annotations/ablation_results.json"))
    args = p.parse_args()
    run_ablation_suite(args.dataset_root, out_path=args.out)
