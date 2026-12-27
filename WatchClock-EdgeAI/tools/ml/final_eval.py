"""Final Dataset V1 Evaluation: Causal Resampling Audit, EXP11A/B, Temporal Decision, Personalized Mode & Holdout."""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from scipy.signal import butter, sosfilt, sosfilt_zi
import torch
import torch.nn as nn

from .dataset_v1 import (
    ACC_COLS,
    ALL_6_COLS,
    GYR_COLS,
    LOSO_FOLDS,
    load_segment_signal_resampled,
    load_verified_segments,
)
from .external_strikewatch import load_strikewatch_segments
from .fusion_domain import (
    align_predictions_by_end_time,
    build_segments_windows,
    compute_calibration_metrics,
    compute_complementarity,
    slice_windows_with_end_times,
    _balanced_domain_weights,
    _norm_fit_transform,
)
from .models import (
    TinyML1DCNN,
    TinyML1DSepCNN,
    count_model_params,
    estimate_cnn_macs,
    estimate_sepcnn_macs,
)
from .run_baseline import _compute_metrics, set_global_seed


# ---------------------------------------------------------------------------
# 1. Strict Causal Sensor-Time Reconstruction & 200->100 Hz Resampling (MCU)
# ---------------------------------------------------------------------------

def apply_causal_lowpass_42hz(sig: np.ndarray, fs: float = 200.0) -> np.ndarray:
    """
    Causal 4th-order Butterworth LPF (fc=42 Hz) initialized at sample 0.
    Strictly causal (never reads future samples); matches MCU biquad cascade.
    """
    if len(sig) == 0:
        return sig.astype(np.float32, copy=True)
    sos = butter(4, 42.0, btype="lowpass", fs=fs, output="sos")
    zi_base = sosfilt_zi(sos)
    out = np.empty_like(sig, dtype=np.float64)
    for c in range(sig.shape[1]):
        zi_c = zi_base * float(sig[0, c])
        y_c, _ = sosfilt(sos, sig[:, c].astype(np.float64), zi=zi_c)
        out[:, c] = y_c
    return out.astype(np.float32)


def load_segment_signal_causal(
    dataset_root: Path,
    seg: Dict[str, Any],
    target_hz: float = 100.0,
    channels: Tuple[str, ...] = ACC_COLS,
) -> np.ndarray:
    """
    MCU-faithful strictly causal signal loader:
    - Never uses end-of-session sample i1 for global ODR estimation.
    - Advances sample time forward using observed valid Sensor Time deltas or nominal 202.04 Hz.
    - When downsampling (<0.9*fs), applies causal 42 Hz Butterworth sosfilt + causal 2:1 decimation / ZOH.
    """
    collected = Path(dataset_root) / "collected"
    stem, pid = seg["stem"], seg["participant"]
    meta = json.loads((collected / pid / stem / f"{stem}_meta.json").read_text(encoding="utf-8"))
    acc_lsb = float(meta.get("accel_lsb_per_g") or meta.get("mcu_session_meta", {}).get("accel_lsb_per_g") or 4096)
    gyr_lsb_1000 = float(
        meta.get("gyro_lsb_per_1000dps")
        or meta.get("mcu_session_meta", {}).get("gyro_lsb_per_1000dps")
        or 32768
    )
    gyr_scale = gyr_lsb_1000 / 1000.0

    sidx_l, ts_l, tsv_l = [], [], []
    ch_lists: Dict[str, List[int]] = {c: [] for c in channels}
    with (collected / pid / stem / f"{stem}.csv").open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            sidx_l.append(int(row["sample_index"]))
            ts_l.append(int(row["timestamp_us"]))
            tsv_l.append(int(row["timestamp_valid"]))
            for c in channels:
                ch_lists[c].append(int(row[c]))

    sidx = np.asarray(sidx_l, dtype=np.int64)
    ts_us = np.asarray(ts_l, dtype=np.int64)
    tsv = np.asarray(tsv_l, dtype=np.uint8)

    # Strictly causal sample-time progression
    nom_dt = 1.0 / 202.04
    t_s = np.zeros(len(sidx), dtype=np.float64)
    last_valid_k = -1
    for k in range(len(sidx)):
        if k == 0:
            t_s[k] = 0.0
            if tsv[k] == 1:
                last_valid_k = 0
            continue
        if tsv[k] == 1 and last_valid_k >= 0 and ts_us[k] > ts_us[last_valid_k]:
            dt_est = float(ts_us[k] - ts_us[last_valid_k]) * 1e-6
            t_s[k] = max(t_s[k - 1] + 1e-4, t_s[last_valid_k] + dt_est)
            last_valid_k = k
        else:
            t_s[k] = t_s[k - 1] + max(1, int(sidx[k] - sidx[k - 1])) * nom_dt
            if tsv[k] == 1:
                last_valid_k = k

    # Causal prefix slice up to imu_end_s (never inspects samples past imu_end_s)
    m_causal = (t_s >= max(0.0, seg["imu_start_s"] - 0.25)) & (t_s <= seg["imu_end_s"] + 1e-6)
    t_sub = t_s[m_causal]
    data = np.stack(
        [
            np.asarray(ch_lists[c], dtype=np.float64)[m_causal] / (acc_lsb if c.startswith("a") else gyr_scale)
            for c in channels
        ],
        axis=1,
    )

    if target_hz < 0.9 * 200.0 and len(data) > 8:
        data = apply_causal_lowpass_42hz(data, fs=202.04)

    dt = 1.0 / float(target_hz)
    t_grid = np.arange(seg["imu_start_s"], seg["imu_end_s"] - 1e-6, dt, dtype=np.float64)
    # Causal previous-sample hold (ZOH on causal LPF output, strictly <= t_grid)
    idx_prev = np.clip(np.searchsorted(t_sub, t_grid, side="right") - 1, 0, len(t_sub) - 1)
    return data[idx_prev].astype(np.float32)


# ---------------------------------------------------------------------------
# 2. Model Training Returning Weights, Probabilities & 32-d Embeddings
# ---------------------------------------------------------------------------

def _train_model_full(
    X_train: np.ndarray,
    y_train: np.ndarray,
    arch: str,
    seed: int,
    epochs: int = 30,
    lr: float = 1e-3,
    sample_weights: Optional[np.ndarray] = None,
) -> Tuple[nn.Module, torch.device, np.ndarray, np.ndarray, Dict[str, Any]]:
    set_global_seed(seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    in_c, seq_len = int(X_train.shape[2]), int(X_train.shape[1])
    if arch == "1D-CNN":
        model: nn.Module = TinyML1DCNN(in_channels=in_c, num_classes=2)
        macs = estimate_cnn_macs(in_c, seq_len, 2)
    else:
        model = TinyML1DSepCNN(in_channels=in_c, num_classes=2)
        macs = estimate_sepcnn_macs(in_c, seq_len, 2)
    model = model.to(device)

    mean = X_train.mean(axis=(0, 1), keepdims=True)
    std = np.maximum(1e-6, X_train.std(axis=(0, 1), keepdims=True))
    X_tr_n = ((X_train - mean) / std).astype(np.float32)

    x_t = torch.from_numpy(np.transpose(X_tr_n, (0, 2, 1))).float()
    y_t = torch.from_numpy(y_train).long()
    counts = np.bincount(y_train, minlength=2).astype(np.float32)
    cls_w = counts.sum() / np.maximum(1.0, 2.0 * counts)
    criterion = nn.CrossEntropyLoss(weight=torch.from_numpy(cls_w).to(device))
    optimizer = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-4)

    n_tr = len(x_t)
    bs = 64 if n_tr > 2000 else 32
    rng = np.random.default_rng(seed)
    p_dist = (sample_weights / sample_weights.sum()) if sample_weights is not None else None

    model.train()
    for _ in range(epochs):
        order = torch.from_numpy(rng.choice(n_tr, size=n_tr, replace=True, p=p_dist)).long() if p_dist is not None else torch.randperm(n_tr)
        for idx in order.split(bs):
            bx, by = x_t[idx].to(device), y_t[idx].to(device)
            optimizer.zero_grad()
            loss = criterion(model(bx), by)
            loss.backward()
            optimizer.step()

    n_params = count_model_params(model)
    info = {"params": n_params, "int8_est_kb": round(n_params / 1024.0, 2), "macs": macs}
    return model, device, mean.astype(np.float32), std.astype(np.float32), info


def _infer_probs_and_feats(
    model: nn.Module,
    device: torch.device,
    mean: np.ndarray,
    std: np.ndarray,
    X_raw: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray]:
    X_n = ((X_raw - mean) / std).astype(np.float32)
    x_t = torch.from_numpy(np.transpose(X_n, (0, 2, 1))).float().to(device)
    model.eval()
    with torch.no_grad():
        feats = model.forward_features(x_t)
        logits = model.fc(feats)
        probs = torch.softmax(logits, dim=1)[:, 1].cpu().numpy()
        feats_np = feats.cpu().numpy()
    return probs.astype(np.float64), feats_np.astype(np.float32)


# ---------------------------------------------------------------------------
# 3. Full Audit Metrics (12 Independent Sessions vs 36 Seed-Runs, Per-Speed)
# ---------------------------------------------------------------------------

def summarize_aligned_predictions(
    probs_by_seed: Dict[int, np.ndarray],
    y: np.ndarray,
    pids: np.ndarray,
    trials: np.ndarray,
    speeds: np.ndarray,
    info: Dict[str, Any],
) -> Dict[str, Any]:
    seeds = sorted(probs_by_seed.keys())
    seed_cms, all_y, all_p, all_pr = [], [], [], []
    fold_f1 = {s: [] for _, _, s in LOSO_FOLDS}
    fold_acc = {s: [] for _, _, s in LOSO_FOLDS}
    fold_bal = {s: [] for _, _, s in LOSO_FOLDS}
    fold_hr = {s: [] for _, _, s in LOSO_FOLDS}
    fold_fr = {s: [] for _, _, s in LOSO_FOLDS}
    sess_ok_36, sess_tot_36 = 0, 0
    per_seed_sess = []

    for sd in seeds:
        pr = probs_by_seed[sd]
        pred = (pr >= 0.5).astype(np.int64)
        all_y.append(y); all_p.append(pred); all_pr.append(pr)
        seed_cms.append(np.asarray(_compute_metrics(y, pred)["confusion_matrix"]))
        ok_sd = 0
        for _, _, sub in LOSO_FOLDS:
            ms = pids == sub
            m = _compute_metrics(y[ms], pred[ms])
            fold_f1[sub].append(m["macro_f1"])
            fold_acc[sub].append(m["accuracy"])
            fold_bal[sub].append(m["balanced_accuracy"])
            fold_hr[sub].append(m["heel_recall"])
            fold_fr[sub].append(m["forefoot_recall"])
            for tr in sorted(set(trials[ms])):
                mt = (pids == sub) & (trials == tr)
                yt = int(y[mt][0])
                if (int(np.sum(pred[mt] == 1)) >= int(np.sum(pred[mt] == 0))) == (yt == 1):
                    sess_ok_36 += 1
                    ok_sd += 1
                sess_tot_36 += 1
        per_seed_sess.append(ok_sd)

    # 12 independent sessions evaluated via mean probability across 3 seeds
    ens_probs = np.mean([probs_by_seed[sd] for sd in seeds], axis=0)
    ens_pred = (ens_probs >= 0.5).astype(np.int64)
    ens_sess_ok = 0
    unique_trials = sorted(set(trials))
    for tr in unique_trials:
        mt = trials == tr
        yt = int(y[mt][0])
        if (int(np.sum(ens_pred[mt] == 1)) >= int(np.sum(ens_pred[mt] == 0))) == (yt == 1):
            ens_sess_ok += 1

    y_cat, p_cat, pr_cat = np.concatenate(all_y), np.concatenate(all_p), np.concatenate(all_pr)
    pool = _compute_metrics(y_cat, p_cat)
    cal = compute_calibration_metrics(y_cat, pr_cat)
    spd9 = _compute_metrics(y[np.isclose(speeds, 9.0)], (ens_probs[np.isclose(speeds, 9.0)] >= 0.5).astype(np.int64))
    spd11 = _compute_metrics(y[np.isclose(speeds, 11.0)], (ens_probs[np.isclose(speeds, 11.0)] >= 0.5).astype(np.int64))

    f1_sub = {s: round(float(np.mean(v)), 4) for s, v in fold_f1.items()}
    return {
        "n_windows_per_seed": int(len(y)),
        "acc_mean": round(float(np.mean([np.mean(v) for v in fold_acc.values()])), 4),
        "bal_acc_mean": round(float(np.mean([np.mean(v) for v in fold_bal.values()])), 4),
        "fold_macro_f1": round(float(np.mean(list(f1_sub.values()))), 4),
        "f1_std": round(float(np.std(list(f1_sub.values()))), 4),
        "min_f1": round(float(min(f1_sub.values())), 4),
        "f1_by_subject": f1_sub,
        "heel_rec_by_subject": {s: round(float(np.mean(v)), 4) for s, v in fold_hr.items()},
        "ff_rec_by_subject": {s: round(float(np.mean(v)), 4) for s, v in fold_fr.items()},
        "pooled_macro_f1": pool["macro_f1"],
        "heel_precision": pool["heel_precision"],
        "heel_recall": pool["heel_recall"],
        "forefoot_precision": pool["forefoot_precision"],
        "forefoot_recall": pool["forefoot_recall"],
        "confusion_matrix_sum": np.sum(seed_cms, axis=0).tolist(),
        "speed_9_ens_f1": spd9["macro_f1"],
        "speed_11_ens_f1": spd11["macro_f1"],
        "speed_9_heel_rec": spd9["heel_recall"],
        "speed_11_heel_rec": spd11["heel_recall"],
        "session_12_ens_ok": int(ens_sess_ok),
        "session_per_seed_ok": per_seed_sess,
        "session_36_ok": int(sess_ok_36),
        "session_36_acc": round(sess_ok_36 / max(1, sess_tot_36), 4),
        **cal,
        **info,
    }


# ---------------------------------------------------------------------------
# 4. TASK 3: Causal Temporal Post-Processing (Reset Per Trial)
# ---------------------------------------------------------------------------

def apply_temporal_strategy(
    probs: np.ndarray,
    trials: np.ndarray,
    ends: np.ndarray,
    strategy: str,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Causal temporal post-processing strictly per trial (no cross-trial leakage).
    Returns (pred_class in {0, 1, -1 where -1=UNKNOWN}, is_accepted mask).
    """
    n = len(probs)
    preds = np.empty(n, dtype=np.int64)
    accepted = np.ones(n, dtype=bool)

    for tr in sorted(set(trials)):
        idx = np.flatnonzero(trials == tr)
        idx = idx[np.argsort(ends[idx])]
        p_seq = probs[idx]

        if strategy == "RAW":
            out = (p_seq >= 0.5).astype(np.int64)
        elif strategy in ("MAJ_3", "MAJ_5"):
            k = 3 if strategy == "MAJ_3" else 5
            hard = (p_seq >= 0.5).astype(np.int64)
            out = np.empty(len(hard), dtype=np.int64)
            for i in range(len(hard)):
                win = hard[max(0, i - k + 1) : i + 1]
                out[i] = 1 if int(np.sum(win == 1)) >= int(np.sum(win == 0)) else 0
        elif strategy in ("EMA_04", "EMA_03"):
            alpha = 0.4 if strategy == "EMA_04" else 0.3
            out = np.empty(len(p_seq), dtype=np.int64)
            ema = float(p_seq[0])
            for i in range(len(p_seq)):
                ema = float(p_seq[0]) if i == 0 else (alpha * float(p_seq[i]) + (1.0 - alpha) * ema)
                out[i] = 1 if ema >= 0.5 else 0
        elif strategy == "UNK_RAW_015":
            out = np.full(len(p_seq), -1, dtype=np.int64)
            acc = np.abs(p_seq - 0.5) >= 0.15
            out[acc] = (p_seq[acc] >= 0.5).astype(np.int64)
            accepted[idx] = acc
        elif strategy == "UNK_EMA04_012":
            alpha = 0.4
            out = np.full(len(p_seq), -1, dtype=np.int64)
            ema_arr = np.empty(len(p_seq), dtype=np.float64)
            ema = float(p_seq[0])
            for i in range(len(p_seq)):
                ema = float(p_seq[0]) if i == 0 else (alpha * float(p_seq[i]) + (1.0 - alpha) * ema)
                ema_arr[i] = ema
            acc = np.abs(ema_arr - 0.5) >= 0.12
            out[acc] = (ema_arr[acc] >= 0.5).astype(np.int64)
            accepted[idx] = acc
        else:
            raise ValueError(strategy)
        preds[idx] = out
    return preds, accepted


def eval_temporal_decisions(
    probs_by_seed: Dict[int, np.ndarray],
    y: np.ndarray,
    pids: np.ndarray,
    trials: np.ndarray,
    ends: np.ndarray,
    strategies: Tuple[str, ...] = ("RAW", "MAJ_3", "MAJ_5", "EMA_04", "EMA_03", "UNK_RAW_015", "UNK_EMA04_012"),
) -> Dict[str, Any]:
    seeds = sorted(probs_by_seed.keys())
    out: Dict[str, Any] = {}
    delays = {"RAW": "0s (base W)", "MAJ_3": "+1.0s", "MAJ_5": "+2.0s", "EMA_04": "~1.5s", "EMA_03": "~2.3s", "UNK_RAW_015": "0s (gate)", "UNK_EMA04_012": "~1.5s (gate)"}
    for st in strategies:
        all_accs, all_f1s, sel_accs, sel_f1s = [], [], [], []
        covs, unk_h, unk_f, h_sel_r, f_sel_r = [], [], [], [], []
        fold_all_f1s = {s: [] for _, _, s in LOSO_FOLDS}
        fold_sel_f1s = {s: [] for _, _, s in LOSO_FOLDS}
        for sd in seeds:
            pr = probs_by_seed[sd]
            preds, acc = apply_temporal_strategy(pr, trials, ends, st)
            # All-sample metrics: UNKNOWN (-1) strictly counts as wrong prediction (1 - y)
            preds_penalized = np.where(preds == -1, 1 - y, preds)
            m_all = _compute_metrics(y, preds_penalized)
            all_accs.append(m_all["accuracy"])
            all_f1s.append(m_all["macro_f1"])
            covs.append(float(np.mean(acc)))
            m_h = y == 0
            m_f = y == 1
            unk_h.append(float(np.mean(~acc[m_h])))
            unk_f.append(float(np.mean(~acc[m_f])))
            if np.any(acc):
                m_sel = _compute_metrics(y[acc], preds[acc])
                sel_accs.append(m_sel["accuracy"])
                sel_f1s.append(m_sel["macro_f1"])
                h_sel_r.append(m_sel["heel_recall"])
                f_sel_r.append(m_sel["forefoot_recall"])
            for _, _, sub in LOSO_FOLDS:
                ms = pids == sub
                fold_all_f1s[sub].append(_compute_metrics(y[ms], preds_penalized[ms])["macro_f1"])
                if np.any(acc & ms):
                    fold_sel_f1s[sub].append(_compute_metrics(y[acc & ms], preds[acc & ms])["macro_f1"])

        f1_sub_all = {s: float(np.mean(v)) for s, v in fold_all_f1s.items()}
        f1_sub_sel = {s: float(np.mean(v)) if v else 0.0 for s, v in fold_sel_f1s.items()}
        out[st] = {
            "delay_extra": delays[st],
            "coverage": round(float(np.mean(covs)), 4),
            "unknown_rate": round(1.0 - float(np.mean(covs)), 4),
            "heel_unknown_rate": round(float(np.mean(unk_h)), 4),
            "ff_unknown_rate": round(float(np.mean(unk_f)), 4),
            "all_acc": round(float(np.mean(all_accs)), 4),
            "all_fold_f1": round(float(np.mean(list(f1_sub_all.values()))), 4),
            "all_min_f1": round(float(min(f1_sub_all.values())), 4),
            "sel_acc": round(float(np.mean(sel_accs)) if sel_accs else 0.0, 4),
            "sel_fold_f1": round(float(np.mean(list(f1_sub_sel.values()))), 4),
            "sel_min_f1": round(float(min(f1_sub_sel.values())), 4),
            "sel_heel_rec": round(float(np.mean(h_sel_r)) if h_sel_r else 0.0, 4),
            "sel_ff_rec": round(float(np.mean(f_sel_r)) if f_sel_r else 0.0, 4),
        }
    return out


# ---------------------------------------------------------------------------
# 5. TASK 4: Personalized Calibration (P1 9->11 & P2 11->9, 5/10/20/30s)
# ---------------------------------------------------------------------------

def _calibrate_and_eval(
    feats_cal: np.ndarray,
    probs_cal: np.ndarray,
    y_cal: np.ndarray,
    feats_test: np.ndarray,
    probs_test: np.ndarray,
    y_test: np.ndarray,
    head_weight: np.ndarray,
    head_bias: np.ndarray,
    seed: int = 42,
) -> Dict[str, Dict[str, Any]]:
    """Run GEN_NO_CAL, CAL_THRESH, CAL_CENTROID (32-d), and CAL_HEAD_FT (66 params) on disjoint speed splits."""
    res: Dict[str, Dict[str, Any]] = {}

    # 1. Generic baseline (no calibration)
    res["GEN_NO_CAL"] = _compute_metrics(y_test, (probs_test >= 0.5).astype(np.int64))

    # 2. Threshold Calibration only (search tau maximizing Balanced Accuracy on cal windows)
    best_tau, best_sc = 0.5, -1.0
    for tau in np.linspace(0.05, 0.95, 37):
        pr_c = (probs_cal >= tau).astype(np.int64)
        sc = _compute_metrics(y_cal, pr_c)["balanced_accuracy"] - 1e-4 * abs(float(tau) - 0.5)
        if sc > best_sc:
            best_sc = sc
            best_tau = float(tau)
    res["CAL_THRESH"] = {**_compute_metrics(y_test, (probs_test >= best_tau).astype(np.int64)), "tau": round(best_tau, 3)}

    # 3. Cosine Centroid on 32-d frozen CNN embedding
    fn_cal = feats_cal / np.maximum(1e-6, np.linalg.norm(feats_cal, axis=1, keepdims=True))
    fn_te = feats_test / np.maximum(1e-6, np.linalg.norm(feats_test, axis=1, keepdims=True))
    c0 = fn_cal[y_cal == 0].mean(axis=0); c0 /= max(1e-6, float(np.linalg.norm(c0)))
    c1 = fn_cal[y_cal == 1].mean(axis=0); c1 /= max(1e-6, float(np.linalg.norm(c1)))
    pred_cent = ((fn_te @ c1) >= (fn_te @ c0)).astype(np.int64)
    res["CAL_CENTROID"] = _compute_metrics(y_test, pred_cent)

    # 4. Freeze backbone, fine-tune ONLY linear classifier head (66 params)
    torch.manual_seed(seed)
    lin = nn.Linear(feats_cal.shape[1], 2)
    with torch.no_grad():
        lin.weight.copy_(torch.from_numpy(head_weight))
        lin.bias.copy_(torch.from_numpy(head_bias))
    opt = torch.optim.Adam(lin.parameters(), lr=0.05, weight_decay=1e-2)
    crit = nn.CrossEntropyLoss()
    fc_t = torch.from_numpy(feats_cal)
    yc_t = torch.from_numpy(y_cal).long()
    lin.train()
    for _ in range(50):
        opt.zero_grad()
        loss = crit(lin(fc_t), yc_t)
        loss.backward()
        opt.step()
    lin.eval()
    with torch.no_grad():
        pr_ft = torch.softmax(lin(torch.from_numpy(feats_test)), dim=1)[:, 1].numpy()
    res["CAL_HEAD_FT"] = _compute_metrics(y_test, (pr_ft >= 0.5).astype(np.int64))
    return res


def run_personalized_benchmark(
    model_artifacts_by_fold_seed: Dict[Tuple[str, int], Tuple[nn.Module, torch.device, np.ndarray, np.ndarray]],
    wc_win: Dict[str, Any],
    seeds: Tuple[int, ...],
    cal_secs: Tuple[float, ...] = (5.0, 10.0, 20.0, 30.0),
) -> Dict[str, Any]:
    """
    Evaluate P1 (Calib 9 -> Test 11) and P2 (Calib 11 -> Test 9) across 5/10/20/30s calibration durations.
    Zero shared trials/windows between calibration and test; uses LOSO backbone that excluded test_subject.
    """
    # Map each trial -> start time (min t_end_s - window_duration -> exact chronological index)
    out: Dict[str, Any] = {}
    for cal_s in cal_secs:
        agg: Dict[str, Dict[str, List[Dict[str, Any]]]] = {
            d: {m: [] for m in ("GEN_NO_CAL", "CAL_THRESH", "CAL_CENTROID", "CAL_HEAD_FT")}
            for d in ("P1_9_TO_11", "P2_11_TO_9")
        }
        for _, _, sub in LOSO_FOLDS:
            for sd in seeds:
                mdl, dev, mean, std, _ = model_artifacts_by_fold_seed[(sub, sd)] if len(model_artifacts_by_fold_seed[(sub, sd)]) == 5 else (*model_artifacts_by_fold_seed[(sub, sd)], {})
                probs_all, feats_all = _infer_probs_and_feats(mdl, dev, mean, std, wc_win["X"])
                w_np = mdl.fc.weight.detach().cpu().numpy().copy()
                b_np = mdl.fc.bias.detach().cpu().numpy().copy()

                for dir_key, cal_spd, test_spd in (("P1_9_TO_11", 9.0, 11.0), ("P2_11_TO_9", 11.0, 9.0)):
                    # Calibration indices: first cal_s seconds of each cal_spd trial of `sub`
                    cal_idx_list = []
                    for tr in sorted(set(wc_win["trials"][(wc_win["pids"] == sub) & np.isclose(wc_win["speeds"], cal_spd)])):
                        idx_t = np.flatnonzero(wc_win["trials"] == tr)
                        idx_t = idx_t[np.argsort(wc_win["t_end_s"][idx_t])]
                        t_start = float(wc_win["t_start_s"][idx_t[0]])
                        # Strict constraint: window's ENTIRE span must finish within [t_start, t_start + cal_s]
                        keep = idx_t[wc_win["t_end_s"][idx_t] <= t_start + float(cal_s) + 1e-6]
                        cal_idx_list.append(keep)
                    cal_idx = np.concatenate(cal_idx_list)
                    te_idx = np.flatnonzero((wc_win["pids"] == sub) & np.isclose(wc_win["speeds"], test_spd))
                    assert len(set(wc_win["trials"][cal_idx]).intersection(set(wc_win["trials"][te_idx]))) == 0

                    res_dict = _calibrate_and_eval(
                        feats_all[cal_idx], probs_all[cal_idx], wc_win["y"][cal_idx],
                        feats_all[te_idx], probs_all[te_idx], wc_win["y"][te_idx],
                        w_np, b_np, seed=sd,
                    )
                    for m_name, metrics in res_dict.items():
                        agg[dir_key][m_name].append({"subject": sub, "seed": sd, "n_cal": int(len(cal_idx)), **metrics})

        # Summarize across 3 subjects x 3 seeds for this cal_s
        sec_summary: Dict[str, Any] = {}
        for dir_key in ("P1_9_TO_11", "P2_11_TO_9"):
            sec_summary[dir_key] = {}
            for m_name, recs in agg[dir_key].items():
                by_sub = {sub: round(float(np.mean([r["macro_f1"] for r in recs if r["subject"] == sub])), 4) for _, _, sub in LOSO_FOLDS}
                sec_summary[dir_key][m_name] = {
                    "n_cal_per_subject": recs[0]["n_cal"],
                    "acc_mean": round(float(np.mean([r["accuracy"] for r in recs])), 4),
                    "bal_acc_mean": round(float(np.mean([r["balanced_accuracy"] for r in recs])), 4),
                    "fold_macro_f1": round(float(np.mean(list(by_sub.values()))), 4),
                    "f1_std": round(float(np.std(list(by_sub.values()))), 4),
                    "min_f1": round(float(min(by_sub.values())), 4),
                    "f1_by_subject": by_sub,
                    "heel_rec": round(float(np.mean([r["heel_recall"] for r in recs])), 4),
                    "ff_rec": round(float(np.mean([r["forefoot_recall"] for r in recs])), 4),
                }
        out[f"{int(cal_s)}s"] = sec_summary
    return out


# ---------------------------------------------------------------------------
# 6. Helper to Slice with Speeds & Start Times
# ---------------------------------------------------------------------------

def build_wc_windows_detailed(
    wc_raw: List[Dict[str, Any]],
    sig_key: str,
    window_s: float,
    hz: float,
    clip_abs_g: Optional[float] = None,
) -> Dict[str, Any]:
    xs, ys, pids, trials, ends, starts, spds = [], [], [], [], [], [], []
    for seg in wc_raw:
        sig = seg[sig_key].astype(np.float32, copy=True)
        if clip_abs_g is not None:
            sig = np.clip(sig, -float(clip_abs_g), float(clip_abs_g))
        t0 = float(seg["imu_start_s"])
        Xw, yw, tw = slice_windows_with_end_times(sig, seg["label"], window_s=window_s, hz=hz, overlap=0.5, t_offset_s=t0)
        xs.append(Xw); ys.append(yw); ends.append(tw)
        starts.append(tw - float(window_s))
        pids.extend([seg["participant"]] * len(Xw))
        trials.extend([seg["trial"]] * len(Xw))
        spds.extend([float(seg["speed_kmh"])] * len(Xw))
    return {
        "X": np.concatenate(xs, axis=0),
        "y": np.concatenate(ys, axis=0),
        "pids": np.asarray(pids),
        "trials": np.asarray(trials),
        "t_end_s": np.concatenate(ends, axis=0),
        "t_start_s": np.concatenate(starts, axis=0),
        "speeds": np.asarray(spds, dtype=np.float64),
    }


def _align_with_speeds(
    w_acc: Dict[str, Any],
    p_acc: np.ndarray,
    w_gyr: Dict[str, Any],
    p_gyr: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    pa, pg, y_a, pids_a, tr_a, end_a = align_predictions_by_end_time(
        w_acc["trials"], w_acc["t_end_s"], p_acc,
        w_gyr["trials"], w_gyr["t_end_s"], p_gyr, w_gyr["y"], w_gyr["pids"]
    )
    spd_map = {(str(t), float(e)): float(s) for t, e, s in zip(w_gyr["trials"], w_gyr["t_end_s"], w_gyr["speeds"])}
    spds = np.asarray([spd_map[(str(t), float(e))] for t, e in zip(tr_a, end_a)], dtype=np.float64)
    return pa, pg, y_a, pids_a, tr_a, end_a, spds


# ---------------------------------------------------------------------------
# 7. Main Final Study Runner
# ---------------------------------------------------------------------------

def run_final_v1_study(
    dataset_root: Path,
    sw_root: Path = Path("dataset/external/strikewatch"),
    seeds: Tuple[int, ...] = (42, 101, 2026),
    out_path: Path | None = None,
) -> Dict[str, Any]:
    torch.set_num_threads(4)
    sw_raw = load_strikewatch_segments(sw_root)
    wc_meta = load_verified_segments(dataset_root, include_holdout=False)
    hold_meta = [s for s in load_verified_segments(dataset_root, include_holdout=True) if s["dataset_split_role"] == "NATURAL_HOLDOUT_EVAL"]
    assert len(wc_meta) == 12 and len(hold_meta) == 3

    def _load_wc_list(meta_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [
            {
                "trial": s["trial"],
                "participant": s["participant"],
                "label": s["label"],
                "label_str": s["label_str"],
                "imu_start_s": float(s["imu_start_s"]),
                "speed_kmh": float(s["speed_kmh"] or 9.0),
                # Legacy (sosfiltfilt 100Hz) vs Strict Causal (sosfilt 42Hz + ZOH 100Hz)
                "acc_100_legacy": load_segment_signal_resampled(dataset_root, s, 100.0, ACC_COLS),
                "acc_100_causal": load_segment_signal_causal(dataset_root, s, 100.0, ACC_COLS),
                "gyr_200_causal": load_segment_signal_causal(dataset_root, s, 200.0, GYR_COLS),
            }
            for s in meta_list
        ]

    wc_raw = _load_wc_list(wc_meta)
    hold_raw = _load_wc_list(hold_meta)

    sw_1s = build_segments_windows(sw_raw, "signal_100hz", 1.0, 100.0)
    wc_acc_leg = build_wc_windows_detailed(wc_raw, "acc_100_legacy", 1.0, 100.0)
    wc_acc_cau = build_wc_windows_detailed(wc_raw, "acc_100_causal", 1.0, 100.0)
    wc_acc_leg_c2g = build_wc_windows_detailed(wc_raw, "acc_100_legacy", 1.0, 100.0, clip_abs_g=2.0)
    wc_acc_cau_c2g = build_wc_windows_detailed(wc_raw, "acc_100_causal", 1.0, 100.0, clip_abs_g=2.0)
    wc_gyr = build_wc_windows_detailed(wc_raw, "gyr_200_causal", 2.0, 200.0)

    print("=== Step 1: Training LOSO Models (EXP04, EXP07a Sep/CNN, E7 GYR, Causal vs Legacy) ===", flush=True)
    # 1) E7 GYR 200Hz 2s (stores artifacts for Personalized + Holdout)
    p_e7: Dict[int, np.ndarray] = {sd: np.zeros(len(wc_gyr["y"]), dtype=np.float64) for sd in seeds}
    art_e7: Dict[Tuple[str, int], Tuple[nn.Module, torch.device, np.ndarray, np.ndarray, Dict[str, Any]]] = {}
    for _, _, sub in LOSO_FOLDS:
        m_te = wc_gyr["pids"] == sub
        for sd in seeds:
            mdl, dev, mn, st, inf = _train_model_full(wc_gyr["X"][~m_te], wc_gyr["y"][~m_te], "1D-CNN", sd)
            pr, _ = _infer_probs_and_feats(mdl, dev, mn, st, wc_gyr["X"][m_te])
            p_e7[sd][m_te] = pr
            art_e7[(sub, sd)] = (mdl, dev, mn, st, inf)
    info_e7 = art_e7[("P01", seeds[0])][4]

    # 2) EXP04 ACC 100Hz 1s (Causal preprocessing vs Legacy preprocessing)
    def _run_exp04_art(wc_w: Dict[str, Any]) -> Tuple[Dict[int, np.ndarray], Dict[Tuple[str, int], Any]]:
        ps = {sd: np.zeros(len(wc_w["y"]), dtype=np.float64) for sd in seeds}
        arts: Dict[Tuple[str, int], Any] = {}
        for _, _, sub in LOSO_FOLDS:
            m_te = wc_w["pids"] == sub
            X_mix = np.concatenate([sw_1s["X"], wc_w["X"][~m_te]], axis=0)
            y_mix = np.concatenate([sw_1s["y"], wc_w["y"][~m_te]], axis=0)
            w = _balanced_domain_weights(len(sw_1s["y"]), sw_1s["y"], wc_w["y"][~m_te])
            for sd in seeds:
                mdl, dev, mn, st, inf = _train_model_full(X_mix, y_mix, "1D-CNN", sd, sample_weights=w)
                pr, _ = _infer_probs_and_feats(mdl, dev, mn, st, wc_w["X"][m_te])
                ps[sd][m_te] = pr
                arts[(sub, sd)] = (mdl, dev, mn, st, inf)
        return ps, arts

    p_exp04_cau, art_exp04_cau = _run_exp04_art(wc_acc_cau)
    p_exp04_leg, _ = _run_exp04_art(wc_acc_leg)
    info_acc_cnn = art_exp04_cau[("P01", seeds[0])][4]

    # 3) EXP02 / EXP07a (Train 100% SW -> predict WC & WC_clip2g, both Causal & Legacy)
    p_sw_sep_cau, p_sw_sep_c2g_cau, p_sw_sep_c2g_leg = {}, {}, {}
    p_sw_cnn_cau, p_sw_cnn_c2g_cau, p_sw_cnn_c2g_leg = {}, {}, {}
    art_sw_sep: Dict[Tuple[str, int], Any] = {}
    art_sw_cnn: Dict[Tuple[str, int], Any] = {}
    info_acc_sep: Dict[str, Any] = {}
    for sd in seeds:
        mdl_s, dev_s, mn_s, st_s, info_acc_sep = _train_model_full(sw_1s["X"], sw_1s["y"], "1D-SepCNN", sd)
        p_sw_sep_cau[sd], _ = _infer_probs_and_feats(mdl_s, dev_s, mn_s, st_s, wc_acc_cau["X"])
        p_sw_sep_c2g_cau[sd], _ = _infer_probs_and_feats(mdl_s, dev_s, mn_s, st_s, wc_acc_cau_c2g["X"])
        p_sw_sep_c2g_leg[sd], _ = _infer_probs_and_feats(mdl_s, dev_s, mn_s, st_s, wc_acc_leg_c2g["X"])

        mdl_c, dev_c, mn_c, st_c, _ = _train_model_full(sw_1s["X"], sw_1s["y"], "1D-CNN", sd)
        p_sw_cnn_cau[sd], _ = _infer_probs_and_feats(mdl_c, dev_c, mn_c, st_c, wc_acc_cau["X"])
        p_sw_cnn_c2g_cau[sd], _ = _infer_probs_and_feats(mdl_c, dev_c, mn_c, st_c, wc_acc_cau_c2g["X"])
        p_sw_cnn_c2g_leg[sd], _ = _infer_probs_and_feats(mdl_c, dev_c, mn_c, st_c, wc_acc_leg_c2g["X"])
        for _, _, sub in LOSO_FOLDS:
            art_sw_sep[(sub, sd)] = (mdl_s, dev_s, mn_s, st_s, info_acc_sep)
            art_sw_cnn[(sub, sd)] = (mdl_c, dev_c, mn_c, st_c, info_acc_cnn)

    # Align ALL candidate predictions onto the EXACT SAME 949 t_end timestamps!
    def _align_seed_dict(w_acc_dict: Dict[str, Any], p_dict: Dict[int, np.ndarray]) -> Dict[int, np.ndarray]:
        out_p = {}
        for sd in seeds:
            pa, _, _, _, _, _, _ = _align_with_speeds(w_acc_dict, p_dict[sd], wc_gyr, p_e7[sd])
            out_p[sd] = pa
        return out_p

    _, _, y_al, pids_al, trials_al, ends_al, spds_al = _align_with_speeds(wc_acc_cau, p_exp04_cau[seeds[0]], wc_gyr, p_e7[seeds[0]])
    assert len(y_al) == 949

    a_exp04_cau = _align_seed_dict(wc_acc_cau, p_exp04_cau)
    a_exp04_leg = _align_seed_dict(wc_acc_leg, p_exp04_leg)
    a_exp02_sep_cau = _align_seed_dict(wc_acc_cau, p_sw_sep_cau)
    a_exp07a_sep_cau = _align_seed_dict(wc_acc_cau_c2g, p_sw_sep_c2g_cau)
    a_exp07a_sep_leg = _align_seed_dict(wc_acc_leg_c2g, p_sw_sep_c2g_leg)
    a_exp07a_cnn_cau = _align_seed_dict(wc_acc_cau_c2g, p_sw_cnn_c2g_cau)
    a_exp07a_cnn_leg = _align_seed_dict(wc_acc_leg_c2g, p_sw_cnn_c2g_leg)

    # Fusion 50/50 on the 949 aligned points
    p_exp09 = {sd: 0.5 * a_exp02_sep_cau[sd] + 0.5 * p_e7[sd] for sd in seeds}
    p_exp11a = {sd: 0.5 * a_exp07a_sep_cau[sd] + 0.5 * p_e7[sd] for sd in seeds}
    p_exp11b = {sd: 0.5 * a_exp07a_cnn_cau[sd] + 0.5 * p_e7[sd] for sd in seeds}

    # Train-only inner-fold weighted + threshold tuning for EXP11A/B (never touches test subject)
    def _train_val_weighted_fusion(pa_dict: Dict[int, np.ndarray], pg_dict: Dict[int, np.ndarray]) -> Tuple[Dict[int, np.ndarray], Dict[str, Any]]:
        out_p = {sd: np.zeros(len(y_al), dtype=np.float64) for sd in seeds}
        chosen: Dict[str, Any] = {}
        for _, _, te_sub in LOSO_FOLDS:
            ms_te = pids_al == te_sub
            ms_tr = ~ms_te
            best_cfg, best_sc = (0.5, 0.5), -1.0
            for wa in (0.3, 0.4, 0.5, 0.6, 0.7):
                for tau in (0.40, 0.45, 0.50, 0.55, 0.60):
                    scs = []
                    for sd in seeds:
                        pf = wa * pa_dict[sd][ms_tr] + (1.0 - wa) * pg_dict[sd][ms_tr]
                        m_in = _compute_metrics(y_al[ms_tr], (pf >= tau).astype(np.int64))
                        scs.append(m_in["macro_f1"])
                    if float(np.mean(scs)) > best_sc:
                        best_sc = float(np.mean(scs))
                        best_cfg = (wa, tau)
            chosen[te_sub] = {"w_acc": best_cfg[0], "tau": best_cfg[1]}
            for sd in seeds:
                pf_te = best_cfg[0] * pa_dict[sd][ms_te] + (1.0 - best_cfg[0]) * pg_dict[sd][ms_te]
                # Shift prob around 0.5 so >=0.5 corresponds cleanly to >=tau for shared evaluator
                out_p[sd][ms_te] = np.clip(pf_te - best_cfg[1] + 0.5, 0.0, 1.0)
        return out_p, chosen

    p_exp11a_val, w_11a = _train_val_weighted_fusion(a_exp07a_sep_cau, p_e7)
    p_exp11b_val, w_11b = _train_val_weighted_fusion(a_exp07a_cnn_cau, p_e7)

    info_dual_sep = {"params": info_acc_sep["params"] + info_e7["params"], "int8_est_kb": round(info_acc_sep["int8_est_kb"] + info_e7["int8_est_kb"], 2), "macs": info_acc_sep["macs"] + info_e7["macs"]}
    info_dual_cnn = {"params": info_acc_cnn["params"] + info_e7["params"], "int8_est_kb": round(info_acc_cnn["int8_est_kb"] + info_e7["int8_est_kb"], 2), "macs": info_acc_cnn["macs"] + info_e7["macs"]}

    fair_949 = {
        "E7_GYR_CAUSAL_2S": summarize_aligned_predictions(p_e7, y_al, pids_al, trials_al, spds_al, info_e7),
        "EXP04_ACC_CAUSAL_1S": summarize_aligned_predictions(a_exp04_cau, y_al, pids_al, trials_al, spds_al, info_acc_cnn),
        "EXP04_ACC_LEGACY_1S": summarize_aligned_predictions(a_exp04_leg, y_al, pids_al, trials_al, spds_al, info_acc_cnn),
        "EXP02_SEP_CAUSAL_1S": summarize_aligned_predictions(a_exp02_sep_cau, y_al, pids_al, trials_al, spds_al, info_acc_sep),
        "EXP07a_SEP_CAUSAL_1S": summarize_aligned_predictions(a_exp07a_sep_cau, y_al, pids_al, trials_al, spds_al, info_acc_sep),
        "EXP07a_SEP_LEGACY_1S": summarize_aligned_predictions(a_exp07a_sep_leg, y_al, pids_al, trials_al, spds_al, info_acc_sep),
        "EXP07a_CNN_CAUSAL_1S": summarize_aligned_predictions(a_exp07a_cnn_cau, y_al, pids_al, trials_al, spds_al, info_acc_cnn),
        "EXP07a_CNN_LEGACY_1S": summarize_aligned_predictions(a_exp07a_cnn_leg, y_al, pids_al, trials_al, spds_al, info_acc_cnn),
        "EXP09_FUSE_50_50": summarize_aligned_predictions(p_exp09, y_al, pids_al, trials_al, spds_al, info_dual_sep),
        "EXP11A_FUSE_50_50": summarize_aligned_predictions(p_exp11a, y_al, pids_al, trials_al, spds_al, info_dual_sep),
        "EXP11A_FUSE_VAL_OPT": {**summarize_aligned_predictions(p_exp11a_val, y_al, pids_al, trials_al, spds_al, info_dual_sep), "chosen": w_11a},
        "EXP11B_FUSE_50_50": summarize_aligned_predictions(p_exp11b, y_al, pids_al, trials_al, spds_al, info_dual_cnn),
        "EXP11B_FUSE_VAL_OPT": {**summarize_aligned_predictions(p_exp11b_val, y_al, pids_al, trials_al, spds_al, info_dual_cnn), "chosen": w_11b},
    }

    print("\n=== Fair 949-point t_end Comparison ===", flush=True)
    for k, v in fair_949.items():
        print(
            f"[{k:21s}] FoldF1={v['fold_macro_f1']:.4f}+-{v['f1_std']:.4f} PoolF1={v['pooled_macro_f1']:.4f} "
            f"Min={v['min_f1']:.4f} ({v['f1_by_subject']}) H_R={v['heel_recall']:.3f} F_R={v['forefoot_recall']:.3f} "
            f"12Sess={v['session_12_ens_ok']}/12 ({v['session_36_ok']}/36) ECE={v['ece']:.4f}",
            flush=True,
        )

    # Complementarity for EXP11A & EXP11B
    def _avg_comp(pa_d):
        cs = [compute_complementarity(y_al, pa_d[sd], p_e7[sd]) for sd in seeds]
        return {k: round(float(np.mean([c[k] for c in cs])), 4) for k in cs[0]}

    comp = {
        "EXP09_EXP02Sep_vs_E7": _avg_comp(a_exp02_sep_cau),
        "EXP11A_EXP07aSep_vs_E7": _avg_comp(a_exp07a_sep_cau),
        "EXP11B_EXP07aCNN_vs_E7": _avg_comp(a_exp07a_cnn_cau),
    }
    print("\n=== Complementarity ===", json.dumps(comp), flush=True)

    # === TASK 3: Temporal Decisions ===
    print("\n=== Step 2: Temporal Decisions (Causal MCU Post-processing) ===", flush=True)
    temporal = {
        "E7_GYR_2S": eval_temporal_decisions(p_e7, y_al, pids_al, trials_al, ends_al),
        "EXP07a_CNN_1S": eval_temporal_decisions(a_exp07a_cnn_cau, y_al, pids_al, trials_al, ends_al),
        "EXP09_FUSE": eval_temporal_decisions(p_exp09, y_al, pids_al, trials_al, ends_al),
        "EXP11A_FUSE": eval_temporal_decisions(p_exp11a, y_al, pids_al, trials_al, ends_al),
        "EXP11B_FUSE": eval_temporal_decisions(p_exp11b, y_al, pids_al, trials_al, ends_al),
    }
    for mkey, tmap in temporal.items():
        print(f"  Temporal [{mkey}]: " + " | ".join(f"{s}:AllF1={d['all_fold_f1']:.3f}/SelF1={d['sel_fold_f1']:.3f}(Cov={d['coverage']:.2f})" for s, d in tmap.items()), flush=True)

    # === TASK 4: Personalized Mode (P1 9->11 & P2 11->9, 5/10/20/30s) ===
    print("\n=== Step 3: Personalized Calibration P1 & P2 ===", flush=True)
    pers_e7 = run_personalized_benchmark(art_e7, wc_gyr, seeds)
    pers_exp04 = run_personalized_benchmark(art_exp04_cau, wc_acc_cau, seeds)
    pers_exp07a_cnn = run_personalized_benchmark(art_sw_cnn, wc_acc_cau_c2g, seeds)
    pers_exp07a_sep = run_personalized_benchmark(art_sw_sep, wc_acc_cau_c2g, seeds)

    for pname, pblob in (("E7_GYR_2S", pers_e7), ("EXP04_ACC_1S", pers_exp04), ("EXP07a_CNN_1S", pers_exp07a_cnn), ("EXP07a_SEP_1S", pers_exp07a_sep)):
        print(f"  Personalized [{pname}] @20s:", flush=True)
        for dk in ("P1_9_TO_11", "P2_11_TO_9"):
            print("   ", dk, {k: (v["fold_macro_f1"], v["min_f1"], v["f1_by_subject"]) for k, v in pblob["20s"][dk].items()}, flush=True)

    # === TASK 5: Lock Generic & Personalized Winners Strictly from TRAIN, Then One-Shot Holdout Check ===
    # Compare Generic candidates by (min_f1, fold_macro_f1, -f1_std)
    gen_cands = ["E7_GYR_CAUSAL_2S", "EXP07a_SEP_CAUSAL_1S", "EXP07a_CNN_CAUSAL_1S", "EXP09_FUSE_50_50", "EXP11A_FUSE_50_50", "EXP11B_FUSE_50_50"]
    best_gen = max(gen_cands, key=lambda k: (fair_949[k]["min_f1"], fair_949[k]["fold_macro_f1"]))

    hold_acc_cau = build_wc_windows_detailed(hold_raw, "acc_100_causal", 1.0, 100.0)
    hold_acc_c2g = build_wc_windows_detailed(hold_raw, "acc_100_causal", 1.0, 100.0, clip_abs_g=2.0)
    hold_gyr = build_wc_windows_detailed(hold_raw, "gyr_200_causal", 2.0, 200.0)

    def _eval_holdout_one_shot(cand_name: str) -> List[Dict[str, Any]]:
        rows = []
        for hseg in hold_meta:
            sub, tr = hseg["participant"], hseg["trial"]
            ma = hold_acc_c2g["trials"] == tr
            mg = hold_gyr["trials"] == tr
            seed_accs, seed_pff = [], []
            for sd in seeds:
                mdl_g, dev_g, mn_g, st_g, _ = art_e7[(sub, sd)]
                pg, _ = _infer_probs_and_feats(mdl_g, dev_g, mn_g, st_g, hold_gyr["X"][mg])
                if cand_name == "E7_GYR_CAUSAL_2S":
                    pr = pg
                    yt = hold_gyr["y"][mg]
                elif cand_name == "EXP07a_CNN_CAUSAL_1S":
                    mdl_a, dev_a, mn_a, st_a, _ = art_sw_cnn[(sub, sd)]
                    pr, _ = _infer_probs_and_feats(mdl_a, dev_a, mn_a, st_a, hold_acc_c2g["X"][ma])
                    yt = hold_acc_c2g["y"][ma]
                elif cand_name == "EXP07a_SEP_CAUSAL_1S":
                    mdl_a, dev_a, mn_a, st_a, _ = art_sw_sep[(sub, sd)]
                    pr, _ = _infer_probs_and_feats(mdl_a, dev_a, mn_a, st_a, hold_acc_c2g["X"][ma])
                    yt = hold_acc_c2g["y"][ma]
                else:
                    art_src = art_sw_sep if cand_name == "EXP11A_FUSE_50_50" else art_sw_cnn
                    mdl_a, dev_a, mn_a, st_a, _ = art_src[(sub, sd)]
                    pa_raw, _ = _infer_probs_and_feats(mdl_a, dev_a, mn_a, st_a, hold_acc_c2g["X"][ma])
                    pa, pg_a, yt, _, _, _ = align_predictions_by_end_time(
                        hold_acc_c2g["trials"][ma], hold_acc_c2g["t_end_s"][ma], pa_raw,
                        hold_gyr["trials"][mg], hold_gyr["t_end_s"][mg], pg,
                        hold_gyr["y"][mg], hold_gyr["pids"][mg],
                    )
                    pr = 0.5 * pa + 0.5 * pg_a
                seed_accs.append(float(np.mean((pr >= 0.5).astype(np.int64) == yt)))
                seed_pff.append(float(np.mean(pr)))
            rows.append({
                "trial": tr, "participant": sub, "true_label": hseg["label_str"],
                "win_acc_mean": round(float(np.mean(seed_accs)), 4),
                "win_acc_std": round(float(np.std(seed_accs)), 4),
                "mean_prob_ff": round(float(np.mean(seed_pff)), 4),
                "session_correct": bool((np.mean(seed_pff) >= 0.5) == (hseg["label"] == 1)),
            })
        return rows

    # Also evaluate best single Personalized method (e.g. CAL_HEAD_FT on E7_GYR_2S @20s from controlled 9km/h trials -> Holdout)
    holdout_pers_e7 = []
    for hseg in hold_meta:
        sub, tr = hseg["participant"], hseg["trial"]
        mg_te = hold_gyr["trials"] == tr
        # Calibrate using 20s from controlled 9 km/h sessions of the SAME runner (separate sessions, zero overlap with Holdout)
        cal_idx_l = []
        for c_tr in sorted(set(wc_gyr["trials"][(wc_gyr["pids"] == sub) & np.isclose(wc_gyr["speeds"], 9.0)])):
            it = np.flatnonzero(wc_gyr["trials"] == c_tr)
            it = it[np.argsort(wc_gyr["t_end_s"][it])]
            t0 = float(wc_gyr["t_start_s"][it[0]])
            cal_idx_l.append(it[wc_gyr["t_end_s"][it] <= t0 + 20.0 + 1e-6])
        cal_idx = np.concatenate(cal_idx_l)
        seed_accs = {m: [] for m in ("GEN_NO_CAL", "CAL_THRESH", "CAL_CENTROID", "CAL_HEAD_FT")}
        for sd in seeds:
            mdl, dev, mn, st, _ = art_e7[(sub, sd)]
            pc, fc = _infer_probs_and_feats(mdl, dev, mn, st, wc_gyr["X"][cal_idx])
            pt, ft = _infer_probs_and_feats(mdl, dev, mn, st, hold_gyr["X"][mg_te])
            res_h = _calibrate_and_eval(
                fc, pc, wc_gyr["y"][cal_idx], ft, pt, hold_gyr["y"][mg_te],
                mdl.fc.weight.detach().cpu().numpy().copy(), mdl.fc.bias.detach().cpu().numpy().copy(), seed=sd
            )
            for m in seed_accs:
                seed_accs[m].append(res_h[m]["accuracy"])
        holdout_pers_e7.append({
            "trial": tr, "participant": sub, "true_label": hseg["label_str"],
            **{f"{m}_acc": round(float(np.mean(v)), 4) for m, v in seed_accs.items()},
        })

    out = {
        "seeds": list(seeds),
        "n_aligned_949": int(len(y_al)),
        "fair_949": fair_949,
        "complementarity": comp,
        "temporal_decisions": temporal,
        "personalized": {
            "E7_GYR_2S": pers_e7,
            "EXP04_ACC_1S": pers_exp04,
            "EXP07a_CNN_1S": pers_exp07a_cnn,
            "EXP07a_SEP_1S": pers_exp07a_sep,
        },
        "locked_generic_candidate": best_gen,
        "holdout_generic_eval": _eval_holdout_one_shot(best_gen),
        "holdout_e7_personalized_from_ctrl9_20s": holdout_pers_e7,
    }
    if out_path is not None:
        out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Final Dataset V1 Evaluation (Audit, EXP11, Temporal, Personalized)")
    p.add_argument("--dataset-root", type=Path, default=Path("dataset"))
    p.add_argument("--sw-root", type=Path, default=Path("dataset/external/strikewatch"))
    p.add_argument("--out", type=Path, default=Path("dataset/annotations/final_v1_eval_results.json"))
    args = p.parse_args()
    run_final_v1_study(args.dataset_root, sw_root=args.sw_root, out_path=args.out)
