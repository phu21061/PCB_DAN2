"""LOSO Baseline Training Runner (M11-M13: 6-axis IMU 100/200 Hz x 1s/2s, RF & 1D-CNN, Multi-Seed & Natural Holdout)."""

from __future__ import annotations

import argparse
import io
import json
import pickle
from pathlib import Path
import random
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from sklearn.metrics import (
    accuracy_score,
    balanced_accuracy_score,
    confusion_matrix,
    f1_score,
    precision_score,
    recall_score,
)
import torch
import torch.nn as nn

from .dataset_v1 import (
    ALL_6_COLS,
    LOSO_FOLDS,
    build_loso_fold_windows,
    load_segment_signal_resampled,
    load_verified_segments,
    slice_windows,
)
from .features import extract_tabular_features, get_tabular_feature_names
from .models import TinyML1DCNN, build_random_forest, count_model_params, estimate_cnn_macs

# 2x2 IMU 6-axis experiment grid (100 Hz anti-aliased vs 200 Hz)
EXPERIMENTS: Dict[str, Tuple[Tuple[str, ...], float]] = {
    "IMU6_100Hz": (ALL_6_COLS, 100.0),
    "IMU6_200Hz": (ALL_6_COLS, 200.0),
}


def set_global_seed(seed: int) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


def _compute_metrics(y_true: np.ndarray, y_pred: np.ndarray) -> Dict[str, Any]:
    prec_c = precision_score(y_true, y_pred, labels=[0, 1], average=None, zero_division=0)
    rec_c = recall_score(y_true, y_pred, labels=[0, 1], average=None, zero_division=0)
    return {
        "accuracy": round(float(accuracy_score(y_true, y_pred)), 4),
        "balanced_accuracy": round(float(balanced_accuracy_score(y_true, y_pred)), 4),
        "macro_f1": round(float(f1_score(y_true, y_pred, average="macro", zero_division=0)), 4),
        "heel_precision": round(float(prec_c[0]), 4),
        "heel_recall": round(float(rec_c[0]), 4),
        "forefoot_precision": round(float(prec_c[1]), 4),
        "forefoot_recall": round(float(rec_c[1]), 4),
        "confusion_matrix": confusion_matrix(y_true, y_pred, labels=[0, 1]).tolist(),
        "n_test": int(len(y_true)),
    }


def _compute_breakdowns(
    y_true: np.ndarray,
    y_pred: np.ndarray,
    prob_ff: np.ndarray,
    test_meta: List[Tuple[str, str, str, Optional[float]]],
) -> Dict[str, Any]:
    speeds = np.array([m[3] if m[3] is not None else -1.0 for m in test_meta], dtype=np.float64)
    trials = [m[0] for m in test_meta]

    by_speed: Dict[str, Any] = {}
    for spd in (9.0, 11.0):
        mask = np.isclose(speeds, spd)
        if np.any(mask):
            by_speed[f"{spd:.1f}"] = _compute_metrics(y_true[mask], y_pred[mask])

    trial_results: List[Dict[str, Any]] = []
    seen_trials = sorted(set(trials))
    n_correct_vote = 0
    n_correct_prob = 0
    for tr in seen_trials:
        idx = np.array([i for i, t in enumerate(trials) if t == tr], dtype=np.int64)
        yt = int(y_true[idx[0]])
        preds_tr = y_pred[idx]
        probs_tr = prob_ff[idx]
        win_acc = float(np.mean(preds_tr == yt))
        mean_p_ff = float(np.mean(probs_tr))
        vote_ff = int(np.sum(preds_tr == 1))
        vote_h = int(np.sum(preds_tr == 0))
        pred_vote = 1 if vote_ff >= vote_h else 0
        pred_prob = 1 if mean_p_ff >= 0.5 else 0
        if pred_vote == yt:
            n_correct_vote += 1
        if pred_prob == yt:
            n_correct_prob += 1
        trial_results.append({
            "trial": tr,
            "true_label": "FOREFOOT" if yt == 1 else "HEEL",
            "speed_kmh": test_meta[int(idx[0])][3],
            "n_windows": int(len(idx)),
            "window_acc": round(win_acc, 4),
            "pred_heel_windows": vote_h,
            "pred_ff_windows": vote_ff,
            "mean_prob_forefoot": round(mean_p_ff, 4),
            "session_pred_vote": "FOREFOOT" if pred_vote == 1 else "HEEL",
            "session_pred_prob": "FOREFOOT" if pred_prob == 1 else "HEEL",
            "session_vote_correct": bool(pred_vote == yt),
        })

    return {
        "by_speed": by_speed,
        "by_trial": trial_results,
        "session_correct_vote": n_correct_vote,
        "session_correct_prob": n_correct_prob,
        "session_total": len(seen_trials),
        "session_accuracy_vote": round(n_correct_vote / max(1, len(seen_trials)), 4),
    }


def _train_1d_cnn(
    X_train: np.ndarray,
    y_train: np.ndarray,
    seed: int = 42,
    epochs: int = 30,
    batch_size: int = 32,
) -> Tuple[TinyML1DCNN, torch.device, int, float, float, int, float]:
    set_global_seed(seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

    x_tr_t = torch.from_numpy(np.transpose(X_train, (0, 2, 1))).float()
    y_tr_t = torch.from_numpy(y_train).long()

    counts = np.bincount(y_train, minlength=2).astype(np.float32)
    weights = counts.sum() / np.maximum(1.0, 2.0 * counts)
    criterion = nn.CrossEntropyLoss(weight=torch.from_numpy(weights).to(device))

    in_c = int(X_train.shape[2])
    seq_len = int(X_train.shape[1])
    model = TinyML1DCNN(in_channels=in_c, num_classes=2).to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=1e-3, weight_decay=1e-4)
    n_tr = len(x_tr_t)

    # Fixed epoch budget (never early-stop or tune on test_subject)
    t0 = time.perf_counter()
    model.train()
    for _ in range(epochs):
        for idx in torch.randperm(n_tr).split(batch_size):
            bx, by = x_tr_t[idx].to(device), y_tr_t[idx].to(device)
            optimizer.zero_grad()
            loss = criterion(model(bx), by)
            loss.backward()
            optimizer.step()
    train_s = time.perf_counter() - t0

    n_params = count_model_params(model)
    macs = estimate_cnn_macs(in_c, seq_len, num_classes=2)
    buf = io.BytesIO()
    torch.save(model.state_dict(), buf)
    fp32_kb = len(buf.getvalue()) / 1024.0
    int8_est_kb = n_params / 1024.0

    return model, device, n_params, round(fp32_kb, 2), round(int8_est_kb, 2), macs, round(train_s, 2)


def _predict_1d_cnn(model: TinyML1DCNN, device: torch.device, X: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    x_t = torch.from_numpy(np.transpose(X, (0, 2, 1))).float().to(device)
    model.eval()
    with torch.no_grad():
        logits = model(x_t)
        probs = torch.softmax(logits, dim=1).cpu().numpy()
        preds = np.argmax(probs, axis=1)
    return preds, probs[:, 1]


def run_experiment_suite(
    dataset_root: Path,
    experiments: Tuple[str, ...] = ("IMU6_100Hz", "IMU6_200Hz"),
    windows_s: Tuple[float, ...] = (1.0, 2.0),
    rf_seed: int = 42,
    cnn_seeds: Tuple[int, ...] = (42, 101, 2026),
    epochs: int = 30,
    out_path: Path | None = None,
) -> Dict[str, Any]:
    torch.set_num_threads(4)
    segments = load_verified_segments(dataset_root, include_holdout=False)
    holdout_segments = [
        s for s in load_verified_segments(dataset_root, include_holdout=True)
        if s["dataset_split_role"] == "NATURAL_HOLDOUT_EVAL"
    ]
    signal_cache: Dict[Tuple[str, float, Tuple[str, ...]], np.ndarray] = {}

    all_results: Dict[str, Any] = {
        "rf_seed": rf_seed,
        "cnn_seeds": list(cnn_seeds),
        "epochs": epochs,
        "n_train_segments": len(segments),
        "n_holdout_segments": len(holdout_segments),
        "runs": [],
    }

    trained_fold_artifacts: Dict[Tuple[str, float, str], Dict[str, Any]] = {}

    for exp_id in experiments:
        channels, hz = EXPERIMENTS[exp_id]
        feat_names = get_tabular_feature_names(channels)

        for win_s in windows_s:
            rf_folds: List[Dict[str, Any]] = []
            cnn_fold_runs: List[Dict[str, Any]] = []
            cnn_folds_agg: List[Dict[str, Any]] = []
            rf_importances_acc = np.zeros(len(feat_names), dtype=np.float64)

            for fold_name, train_subs, test_sub in LOSO_FOLDS:
                bundle = build_loso_fold_windows(
                    dataset_root=dataset_root,
                    segments=segments,
                    train_subjects=train_subs,
                    test_subject=test_sub,
                    target_hz=hz,
                    window_s=win_s,
                    channels=channels,
                    overlap=0.5,
                    signal_cache=signal_cache,
                )

                # --- Random Forest on Train fold ---
                t0 = time.perf_counter()
                F_tr = extract_tabular_features(bundle["X_train_raw"], fs=hz, channels=channels)
                F_te = extract_tabular_features(bundle["X_test_raw"], fs=hz, channels=channels)
                rf = build_random_forest(seed=rf_seed)
                rf.fit(F_tr, bundle["y_train"])
                rf_time = time.perf_counter() - t0
                rf_importances_acc += rf.feature_importances_
                rf_probs = rf.predict_proba(F_te)[:, 1]
                rf_pred = (rf_probs >= 0.5).astype(np.int64)
                rf_m = _compute_metrics(bundle["y_test"], rf_pred)
                rf_bd = _compute_breakdowns(bundle["y_test"], rf_pred, rf_probs, bundle["test_meta"])
                rf_kb = len(pickle.dumps(rf)) / 1024.0
                rf_folds.append({
                    "fold": fold_name,
                    "test_subject": test_sub,
                    "n_train": int(len(bundle["y_train"])),
                    **rf_m,
                    **rf_bd,
                    "model_kb": round(rf_kb, 1),
                    "train_s": round(rf_time, 2),
                })

                # --- 1D-CNN across >= 3 seeds ---
                seed_records: List[Dict[str, Any]] = []
                cnn_models_for_fold: List[Tuple[int, TinyML1DCNN, torch.device]] = []
                for cseed in cnn_seeds:
                    model, device, n_params, fp32_kb, int8_kb, macs, ctime = _train_1d_cnn(
                        bundle["X_train"], bundle["y_train"], seed=cseed, epochs=epochs
                    )
                    cpred, cprobs = _predict_1d_cnn(model, device, bundle["X_test"])
                    cm = _compute_metrics(bundle["y_test"], cpred)
                    cbd = _compute_breakdowns(bundle["y_test"], cpred, cprobs, bundle["test_meta"])
                    rec = {
                        "fold": fold_name,
                        "test_subject": test_sub,
                        "seed": cseed,
                        "n_train": int(len(bundle["y_train"])),
                        **cm,
                        **cbd,
                        "params": n_params,
                        "fp32_kb": fp32_kb,
                        "int8_est_kb": int8_kb,
                        "macs": macs,
                        "train_s": ctime,
                    }
                    seed_records.append(rec)
                    cnn_fold_runs.append(rec)
                    cnn_models_for_fold.append((cseed, model, device))

                cnn_folds_agg.append({
                    "fold": fold_name,
                    "test_subject": test_sub,
                    "acc_mean": round(float(np.mean([r["accuracy"] for r in seed_records])), 4),
                    "acc_std": round(float(np.std([r["accuracy"] for r in seed_records])), 4),
                    "bal_acc_mean": round(float(np.mean([r["balanced_accuracy"] for r in seed_records])), 4),
                    "bal_acc_std": round(float(np.std([r["balanced_accuracy"] for r in seed_records])), 4),
                    "f1_mean": round(float(np.mean([r["macro_f1"] for r in seed_records])), 4),
                    "f1_std": round(float(np.std([r["macro_f1"] for r in seed_records])), 4),
                    "session_acc_mean": round(float(np.mean([r["session_accuracy_vote"] for r in seed_records])), 4),
                    "seed_runs": seed_records,
                })
                print(
                    f"[{exp_id} W={win_s:.1f}s] {fold_name} ({test_sub}): "
                    f"RF F1={rf_folds[-1]['macro_f1']:.3f} ({rf_folds[-1]['train_s']}s) | "
                    f"CNN F1={cnn_folds_agg[-1]['f1_mean']:.3f}+-{cnn_folds_agg[-1]['f1_std']:.3f}",
                    flush=True,
                )

                trained_fold_artifacts[(exp_id, win_s, test_sub)] = {
                    "scaler_mean": np.array(bundle["scaler_mean"], dtype=np.float32),
                    "scaler_std": np.array(bundle["scaler_std"], dtype=np.float32),
                    "rf": rf,
                    "cnn_models": cnn_models_for_fold,
                }

            # Top RF features averaged across the 3 folds
            avg_imp = rf_importances_acc / len(LOSO_FOLDS)
            top_idx = np.argsort(avg_imp)[::-1][:10]
            top_feats = [{"feature": feat_names[int(i)], "importance": round(float(avg_imp[int(i)]), 4)} for i in top_idx]

            # Aggregate RF across folds
            def _agg_rf(folds: List[Dict[str, Any]]) -> Dict[str, Any]:
                sess_ok = sum(x["session_correct_vote"] for x in folds)
                sess_tot = sum(x["session_total"] for x in folds)
                cm_sum = np.sum([np.array(x["confusion_matrix"]) for x in folds], axis=0)
                s9 = [x["by_speed"]["9.0"]["accuracy"] for x in folds if "9.0" in x["by_speed"]]
                s11 = [x["by_speed"]["11.0"]["accuracy"] for x in folds if "11.0" in x["by_speed"]]
                return {
                    "acc_mean": round(float(np.mean([x["accuracy"] for x in folds])), 4),
                    "acc_std": round(float(np.std([x["accuracy"] for x in folds])), 4),
                    "bal_acc_mean": round(float(np.mean([x["balanced_accuracy"] for x in folds])), 4),
                    "bal_acc_std": round(float(np.std([x["balanced_accuracy"] for x in folds])), 4),
                    "f1_mean": round(float(np.mean([x["macro_f1"] for x in folds])), 4),
                    "f1_std": round(float(np.std([x["macro_f1"] for x in folds])), 4),
                    "heel_prec_mean": round(float(np.mean([x["heel_precision"] for x in folds])), 4),
                    "heel_rec_mean": round(float(np.mean([x["heel_recall"] for x in folds])), 4),
                    "ff_prec_mean": round(float(np.mean([x["forefoot_precision"] for x in folds])), 4),
                    "ff_rec_mean": round(float(np.mean([x["forefoot_recall"] for x in folds])), 4),
                    "speed_9_acc_mean": round(float(np.mean(s9)), 4) if s9 else None,
                    "speed_11_acc_mean": round(float(np.mean(s11)), 4) if s11 else None,
                    "session_correct": int(sess_ok),
                    "session_total": int(sess_tot),
                    "session_acc": round(sess_ok / max(1, sess_tot), 4),
                    "confusion_matrix_sum": cm_sum.tolist(),
                    "model_kb": round(float(np.mean([x["model_kb"] for x in folds])), 2),
                }

            # Aggregate CNN across folds (first fold-level averages, then mean/std across 3 folds + overall 9 runs)
            def _agg_cnn(folds_agg: List[Dict[str, Any]], raw_runs: List[Dict[str, Any]]) -> Dict[str, Any]:
                cm_sum = np.sum([np.array(r["confusion_matrix"]) for r in raw_runs], axis=0)
                s9 = [r["by_speed"]["9.0"]["accuracy"] for r in raw_runs if "9.0" in r["by_speed"]]
                s11 = [r["by_speed"]["11.0"]["accuracy"] for r in raw_runs if "11.0" in r["by_speed"]]
                sess_ok = sum(r["session_correct_vote"] for r in raw_runs)
                sess_tot = sum(r["session_total"] for r in raw_runs)
                return {
                    "acc_mean": round(float(np.mean([f["acc_mean"] for f in folds_agg])), 4),
                    "acc_std_folds": round(float(np.std([f["acc_mean"] for f in folds_agg])), 4),
                    "bal_acc_mean": round(float(np.mean([f["bal_acc_mean"] for f in folds_agg])), 4),
                    "bal_acc_std_folds": round(float(np.std([f["bal_acc_mean"] for f in folds_agg])), 4),
                    "f1_mean": round(float(np.mean([f["f1_mean"] for f in folds_agg])), 4),
                    "f1_std_folds": round(float(np.std([f["f1_mean"] for f in folds_agg])), 4),
                    "f1_std_all_runs": round(float(np.std([r["macro_f1"] for r in raw_runs])), 4),
                    "heel_prec_mean": round(float(np.mean([r["heel_precision"] for r in raw_runs])), 4),
                    "heel_rec_mean": round(float(np.mean([r["heel_recall"] for r in raw_runs])), 4),
                    "ff_prec_mean": round(float(np.mean([r["forefoot_precision"] for r in raw_runs])), 4),
                    "ff_rec_mean": round(float(np.mean([r["forefoot_recall"] for r in raw_runs])), 4),
                    "speed_9_acc_mean": round(float(np.mean(s9)), 4) if s9 else None,
                    "speed_11_acc_mean": round(float(np.mean(s11)), 4) if s11 else None,
                    "session_correct": int(sess_ok),
                    "session_total": int(sess_tot),
                    "session_acc": round(sess_ok / max(1, sess_tot), 4),
                    "confusion_matrix_sum_9runs": cm_sum.tolist(),
                    "params": raw_runs[0]["params"],
                    "fp32_kb": raw_runs[0]["fp32_kb"],
                    "int8_est_kb": raw_runs[0]["int8_est_kb"],
                    "macs": raw_runs[0]["macs"],
                }

            all_results["runs"].append({
                "experiment": exp_id,
                "channels": list(channels),
                "hz": hz,
                "window_s": win_s,
                "rf_summary": _agg_rf(rf_folds),
                "rf_top_features": top_feats,
                "rf_folds": rf_folds,
                "cnn_summary": _agg_cnn(cnn_folds_agg, cnn_fold_runs),
                "cnn_folds": cnn_folds_agg,
            })

    # Select best RF & best CNN STRICTLY on LOSO training runs (never touching Natural Holdout)
    best_rf_run = max(all_results["runs"], key=lambda r: (r["rf_summary"]["bal_acc_mean"], r["rf_summary"]["f1_mean"]))
    best_cnn_run = max(all_results["runs"], key=lambda r: (r["cnn_summary"]["bal_acc_mean"], r["cnn_summary"]["f1_mean"]))

    def _eval_holdout_for_config(exp_id: str, win_s: float, kind: str) -> List[Dict[str, Any]]:
        channels, hz = EXPERIMENTS[exp_id]
        out_rows: List[Dict[str, Any]] = []
        for hseg in holdout_segments:
            pid = hseg["participant"]
            sig = load_segment_signal_resampled(dataset_root, hseg, target_hz=hz, channels=channels)
            Xw, yw = slice_windows(sig, hseg["label"], window_s=win_s, hz=hz, overlap=0.5)
            art = trained_fold_artifacts[(exp_id, win_s, pid)]

            if kind == "rf":
                Fh = extract_tabular_features(Xw, fs=hz, channels=channels)
                probs = art["rf"].predict_proba(Fh)[:, 1]
                preds = (probs >= 0.5).astype(np.int64)
                n_ff = int(np.sum(preds == 1))
                n_h = int(np.sum(preds == 0))
                vote = "FOREFOOT" if n_ff >= n_h else "HEEL"
                out_rows.append({
                    "trial": hseg["trial"],
                    "participant": pid,
                    "true_label": hseg["label_str"],
                    "speed_kmh": hseg.get("speed_kmh"),
                    "n_windows": int(len(yw)),
                    "window_acc": round(float(np.mean(preds == yw)), 4),
                    "pred_heel_windows": n_h,
                    "pred_ff_windows": n_ff,
                    "mean_prob_forefoot": round(float(np.mean(probs)), 4),
                    "session_pred_vote": vote,
                    "session_correct": bool(vote == hseg["label_str"]),
                })
            else:
                mean = art["scaler_mean"].reshape(1, 1, -1)
                std = art["scaler_std"].reshape(1, 1, -1)
                Xw_norm = ((Xw - mean) / std).astype(np.float32)
                seed_evals = []
                for cseed, model, device in art["cnn_models"]:
                    preds, probs = _predict_1d_cnn(model, device, Xw_norm)
                    n_ff = int(np.sum(preds == 1))
                    n_h = int(np.sum(preds == 0))
                    vote = "FOREFOOT" if n_ff >= n_h else "HEEL"
                    seed_evals.append({
                        "seed": cseed,
                        "window_acc": round(float(np.mean(preds == yw)), 4),
                        "pred_heel_windows": n_h,
                        "pred_ff_windows": n_ff,
                        "mean_prob_forefoot": round(float(np.mean(probs)), 4),
                        "session_pred_vote": vote,
                        "session_correct": bool(vote == hseg["label_str"]),
                    })
                out_rows.append({
                    "trial": hseg["trial"],
                    "participant": pid,
                    "true_label": hseg["label_str"],
                    "speed_kmh": hseg.get("speed_kmh"),
                    "n_windows": int(len(yw)),
                    "window_acc_mean": round(float(np.mean([s["window_acc"] for s in seed_evals])), 4),
                    "window_acc_std": round(float(np.std([s["window_acc"] for s in seed_evals])), 4),
                    "mean_prob_forefoot": round(float(np.mean([s["mean_prob_forefoot"] for s in seed_evals])), 4),
                    "session_correct_seeds": sum(1 for s in seed_evals if s["session_correct"]),
                    "seed_evals": seed_evals,
                })
        return out_rows

    all_results["natural_holdout_evaluation"] = {
        "selected_rf_config": {"experiment": best_rf_run["experiment"], "hz": best_rf_run["hz"], "window_s": best_rf_run["window_s"]},
        "selected_cnn_config": {"experiment": best_cnn_run["experiment"], "hz": best_cnn_run["hz"], "window_s": best_cnn_run["window_s"]},
        "rf_holdout": _eval_holdout_for_config(best_rf_run["experiment"], best_rf_run["window_s"], "rf"),
        "cnn_holdout": _eval_holdout_for_config(best_cnn_run["experiment"], best_cnn_run["window_s"], "cnn"),
    }

    if out_path is not None:
        out_path.write_text(json.dumps(all_results, indent=2), encoding="utf-8")
    return all_results


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="watch_clock LOSO Baseline Runner")
    p.add_argument("--dataset-root", type=Path, default=Path("dataset"))
    p.add_argument("--rf-seed", type=int, default=42)
    p.add_argument("--epochs", type=int, default=30)
    p.add_argument("--out", type=Path, default=None)
    args = p.parse_args()
    res = run_experiment_suite(args.dataset_root, rf_seed=args.rf_seed, epochs=args.epochs, out_path=args.out)
    if args.out is not None:
        print(f"SAVED {args.out}")
    else:
        print(json.dumps(res, indent=2))
