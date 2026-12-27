"""Complementarity Audit, Causal Late Fusion (EXP08/09/10) & Domain Shift Study (EXP06/07)."""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import torch
import torch.nn as nn

from .ablation import apply_causal_highpass_05hz
from .dataset_v1 import (
    ACC_COLS,
    GYR_COLS,
    LOSO_FOLDS,
    load_segment_signal_resampled,
    load_verified_segments,
)
from .external_strikewatch import load_strikewatch_segments
from .models import (
    TinyML1DCNN,
    TinyML1DSepCNN,
    count_model_params,
    estimate_cnn_macs,
    estimate_sepcnn_macs,
)
from .run_baseline import _compute_metrics, set_global_seed


def slice_windows_with_end_times(
    signal: np.ndarray,
    label: int,
    window_s: float,
    hz: float,
    overlap: float = 0.5,
    t_offset_s: float = 0.0,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Slice one contiguous segment into sliding windows and return exact causal window end times
    t_end_s = t_offset_s + (start + win_len) / hz (uses only samples <= t_end_s).
    """
    win_len = int(round(window_s * hz))
    step = max(1, int(round(win_len * (1.0 - overlap))))
    if len(signal) < win_len:
        return (
            np.empty((0, win_len, signal.shape[1]), dtype=np.float32),
            np.empty((0,), dtype=np.int64),
            np.empty((0,), dtype=np.float64),
        )
    wins, ends = [], []
    for start in range(0, len(signal) - win_len + 1, step):
        wins.append(signal[start : start + win_len])
        ends.append(round(float(t_offset_s + (start + win_len) / float(hz)), 3))
    X = np.stack(wins, axis=0).astype(np.float32)
    y = np.full((len(wins),), int(label), dtype=np.int64)
    return X, y, np.asarray(ends, dtype=np.float64)


def build_segments_windows(
    segments: List[Dict[str, Any]],
    sig_key: str,
    window_s: float,
    hz: float,
    overlap: float = 0.5,
    hpf_05hz: bool = False,
    clip_abs_g: Optional[float] = None,
) -> Dict[str, Any]:
    """Slice list of segments with optional segment-causal HPF or simulated clipping (never mutates raw)."""
    xs, ys, pids, trials, ends = [], [], [], [], []
    for seg in segments:
        sig = seg[sig_key].astype(np.float32, copy=True)
        if clip_abs_g is not None:
            sig = np.clip(sig, -float(clip_abs_g), float(clip_abs_g))
        if hpf_05hz:
            sig = apply_causal_highpass_05hz(sig, fs=hz)
        t0 = float(seg.get("imu_start_s", 0.0))
        Xw, yw, tw = slice_windows_with_end_times(sig, seg["label"], window_s=window_s, hz=hz, overlap=overlap, t_offset_s=t0)
        if len(Xw) == 0:
            continue
        xs.append(Xw)
        ys.append(yw)
        ends.append(tw)
        pids.extend([seg["participant"]] * len(Xw))
        trials.extend([seg["trial"]] * len(Xw))
    return {
        "X": np.concatenate(xs, axis=0),
        "y": np.concatenate(ys, axis=0),
        "pids": np.asarray(pids),
        "trials": np.asarray(trials),
        "t_end_s": np.concatenate(ends, axis=0),
    }


def compute_calibration_metrics(y_true: np.ndarray, prob_ff: np.ndarray, n_bins: int = 10) -> Dict[str, float]:
    """Compute Expected Calibration Error (ECE), Brier score, and mean confidence right vs wrong."""
    prob = np.clip(prob_ff.astype(np.float64), 1e-7, 1.0 - 1e-7)
    preds = (prob >= 0.5).astype(np.int64)
    conf = np.where(preds == 1, prob, 1.0 - prob)
    correct = (preds == y_true).astype(np.float64)
    brier = float(np.mean((prob - y_true.astype(np.float64)) ** 2))

    ece = 0.0
    bins = np.linspace(0.0, 1.0, n_bins + 1)
    n = float(len(y_true))
    for i in range(n_bins):
        lo, hi = bins[i], bins[i + 1]
        m = (conf >= lo) & (conf <= hi if i == n_bins - 1 else conf < hi)
        if np.any(m):
            ece += (float(np.sum(m)) / n) * abs(float(np.mean(correct[m])) - float(np.mean(conf[m])))

    conf_right = float(np.mean(conf[correct == 1])) if np.any(correct == 1) else 0.0
    conf_wrong = float(np.mean(conf[correct == 0])) if np.any(correct == 0) else 0.0
    return {
        "ece": round(ece, 4),
        "brier": round(brier, 4),
        "conf_when_right": round(conf_right, 4),
        "conf_when_wrong": round(conf_wrong, 4),
    }


def compute_complementarity(y_true: np.ndarray, p_acc: np.ndarray, p_gyr: np.ndarray) -> Dict[str, Any]:
    """Quantify both-right, both-wrong, ACC-only-right, GYR-only-right, error phi correlation, and oracle bound."""
    pred_a = (p_acc >= 0.5).astype(np.int64)
    pred_g = (p_gyr >= 0.5).astype(np.int64)
    ok_a = pred_a == y_true
    ok_g = pred_g == y_true
    n = float(len(y_true))
    both_right = float(np.sum(ok_a & ok_g)) / n
    both_wrong = float(np.sum((~ok_a) & (~ok_g))) / n
    acc_only = float(np.sum(ok_a & (~ok_g))) / n
    gyr_only = float(np.sum((~ok_a) & ok_g)) / n

    err_a = (~ok_a).astype(np.float64)
    err_g = (~ok_g).astype(np.float64)
    if np.std(err_a) > 1e-9 and np.std(err_g) > 1e-9:
        phi = float(np.corrcoef(err_a, err_g)[0, 1])
    else:
        phi = 0.0

    return {
        "n_aligned": int(n),
        "both_right": round(both_right, 4),
        "both_wrong": round(both_wrong, 4),
        "acc_right_gyr_wrong": round(acc_only, 4),
        "acc_wrong_gyr_right": round(gyr_only, 4),
        "error_phi_corr": round(phi, 4),
        "oracle_upper_acc": round(1.0 - both_wrong, 4),
    }


def align_predictions_by_end_time(
    trials_acc: np.ndarray,
    ends_acc: np.ndarray,
    probs_acc: np.ndarray,
    trials_gyr: np.ndarray,
    ends_gyr: np.ndarray,
    probs_gyr: np.ndarray,
    y_gyr: np.ndarray,
    pids_gyr: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Match ACC and GYR window predictions strictly by exact causal (trial, t_end_s)."""
    acc_map: Dict[Tuple[str, float], float] = {
        (str(t), float(e)): float(p) for t, e, p in zip(trials_acc, ends_acc, probs_acc)
    }
    pa, pg, ys, ps, ts, es = [], [], [], [], [], []
    for t, e, p_g, y, pid in zip(trials_gyr, ends_gyr, probs_gyr, y_gyr, pids_gyr):
        key = (str(t), float(e))
        if key in acc_map:
            pa.append(acc_map[key])
            pg.append(float(p_g))
            ys.append(int(y))
            ps.append(str(pid))
            ts.append(str(t))
            es.append(float(e))
    return (
        np.asarray(pa, dtype=np.float64),
        np.asarray(pg, dtype=np.float64),
        np.asarray(ys, dtype=np.int64),
        np.asarray(ps),
        np.asarray(ts),
        np.asarray(es, dtype=np.float64),
    )


def _train_and_predict_probs(
    X_train: np.ndarray,
    y_train: np.ndarray,
    X_test: np.ndarray,
    arch: str,
    seed: int,
    epochs: int = 30,
    lr: float = 1e-3,
    sample_weights: Optional[np.ndarray] = None,
) -> Tuple[np.ndarray, Dict[str, Any]]:
    set_global_seed(seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    in_c = int(X_train.shape[2])
    seq_len = int(X_train.shape[1])
    if arch == "1D-CNN":
        model: nn.Module = TinyML1DCNN(in_channels=in_c, num_classes=2)
        macs = estimate_cnn_macs(in_c, seq_len, 2)
    elif arch == "1D-SepCNN":
        model = TinyML1DSepCNN(in_channels=in_c, num_classes=2)
        macs = estimate_sepcnn_macs(in_c, seq_len, 2)
    else:
        raise ValueError(arch)
    model = model.to(device)

    x_t = torch.from_numpy(np.transpose(X_train, (0, 2, 1))).float()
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

    x_te = torch.from_numpy(np.transpose(X_test, (0, 2, 1))).float().to(device)
    model.eval()
    with torch.no_grad():
        probs = torch.softmax(model(x_te), dim=1)[:, 1].cpu().numpy()

    n_params = count_model_params(model)
    buf = io.BytesIO()
    torch.save(model.state_dict(), buf)
    info = {
        "params": n_params,
        "fp32_kb": round(len(buf.getvalue()) / 1024.0, 2),
        "int8_est_kb": round(n_params / 1024.0, 2),
        "macs": macs,
    }
    return probs.astype(np.float64), info


def _eval_prob_predictions(
    probs_by_seed: Dict[int, np.ndarray],
    y_all: np.ndarray,
    pids_all: np.ndarray,
    trials_all: np.ndarray,
    info: Dict[str, Any],
) -> Dict[str, Any]:
    """Compute FoldMean Macro F1, Pooled Macro F1, Min/Std F1, Class P/R, CM, Session Acc, Calibration."""
    seeds = sorted(probs_by_seed.keys())
    seed_cms = []
    fold_f1_by_subj: Dict[str, List[float]] = {s: [] for _, _, s in LOSO_FOLDS}
    fold_acc_by_subj: Dict[str, List[float]] = {s: [] for _, _, s in LOSO_FOLDS}
    fold_bal_by_subj: Dict[str, List[float]] = {s: [] for _, _, s in LOSO_FOLDS}
    sess_ok = 0
    sess_tot = 0
    all_y_pool, all_p_pool, all_prob_pool = [], [], []

    for sd in seeds:
        pr = probs_by_seed[sd]
        pred = (pr >= 0.5).astype(np.int64)
        all_y_pool.append(y_all)
        all_p_pool.append(pred)
        all_prob_pool.append(pr)
        seed_cms.append(np.asarray(_compute_metrics(y_all, pred)["confusion_matrix"]))

        for _, _, sub in LOSO_FOLDS:
            ms = pids_all == sub
            m = _compute_metrics(y_all[ms], pred[ms])
            fold_f1_by_subj[sub].append(m["macro_f1"])
            fold_acc_by_subj[sub].append(m["accuracy"])
            fold_bal_by_subj[sub].append(m["balanced_accuracy"])

            for tr in sorted(set(trials_all[ms])):
                mt = (pids_all == sub) & (trials_all == tr)
                yt = int(y_all[mt][0])
                p_vote = 1 if int(np.sum(pred[mt] == 1)) >= int(np.sum(pred[mt] == 0)) else 0
                if p_vote == yt:
                    sess_ok += 1
                sess_tot += 1

    f1_subj_mean = {sub: round(float(np.mean(vals)), 4) for sub, vals in fold_f1_by_subj.items()}
    acc_subj_mean = {sub: round(float(np.mean(vals)), 4) for sub, vals in fold_acc_by_subj.items()}
    bal_subj_mean = {sub: round(float(np.mean(vals)), 4) for sub, vals in fold_bal_by_subj.items()}

    y_cat = np.concatenate(all_y_pool)
    p_cat = np.concatenate(all_p_pool)
    prob_cat = np.concatenate(all_prob_pool)
    pooled_m = _compute_metrics(y_cat, p_cat)
    cal_m = compute_calibration_metrics(y_cat, prob_cat)
    cm_sum = np.sum(seed_cms, axis=0).tolist()

    return {
        "acc_mean_folds": round(float(np.mean(list(acc_subj_mean.values()))), 4),
        "acc_std_folds": round(float(np.std(list(acc_subj_mean.values()))), 4),
        "bal_acc_mean_folds": round(float(np.mean(list(bal_subj_mean.values()))), 4),
        "bal_acc_std_folds": round(float(np.std(list(bal_subj_mean.values()))), 4),
        "f1_mean_folds": round(float(np.mean(list(f1_subj_mean.values()))), 4),
        "f1_std_folds": round(float(np.std(list(f1_subj_mean.values()))), 4),
        "min_f1": round(float(min(f1_subj_mean.values())), 4),
        "f1_by_subject": f1_subj_mean,
        "pooled_accuracy": pooled_m["accuracy"],
        "pooled_bal_acc": pooled_m["balanced_accuracy"],
        "pooled_macro_f1": pooled_m["macro_f1"],
        "heel_precision": pooled_m["heel_precision"],
        "heel_recall": pooled_m["heel_recall"],
        "forefoot_precision": pooled_m["forefoot_precision"],
        "forefoot_recall": pooled_m["forefoot_recall"],
        "confusion_matrix_sum": cm_sum,
        "session_correct": sess_ok,
        "session_total": sess_tot,
        "session_acc": round(sess_ok / max(1, sess_tot), 4),
        **cal_m,
        **info,
    }


def _norm_fit_transform(X_tr: np.ndarray, X_te: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    m = X_tr.mean(axis=(0, 1), keepdims=True)
    s = np.maximum(1e-6, X_tr.std(axis=(0, 1), keepdims=True))
    return ((X_tr - m) / s).astype(np.float32), ((X_te - m) / s).astype(np.float32)


def _balanced_domain_weights(n_sw: int, y_sw: np.ndarray, y_wc: np.ndarray) -> np.ndarray:
    y_mix = np.concatenate([y_sw, y_wc], axis=0)
    dom = np.array([0] * n_sw + [1] * len(y_wc))
    w = np.zeros(len(y_mix), dtype=np.float64)
    for d_id in (0, 1):
        for c_id in (0, 1):
            mask = (dom == d_id) & (y_mix == c_id)
            if np.any(mask):
                w[mask] = 1.0 / float(np.sum(mask))
    return w


def _run_exp04_loso(
    sw_win: Dict[str, Any],
    wc_win: Dict[str, Any],
    arch: str,
    seeds: Tuple[int, ...],
) -> Tuple[Dict[int, np.ndarray], Dict[str, Any]]:
    probs_seed = {sd: np.zeros(len(wc_win["y"]), dtype=np.float64) for sd in seeds}
    info: Dict[str, Any] = {}
    for _, _, te_sub in LOSO_FOLDS:
        m_te = wc_win["pids"] == te_sub
        m_tr = ~m_te
        X_mix = np.concatenate([sw_win["X"], wc_win["X"][m_tr]], axis=0)
        y_mix = np.concatenate([sw_win["y"], wc_win["y"][m_tr]], axis=0)
        w = _balanced_domain_weights(len(sw_win["y"]), sw_win["y"], wc_win["y"][m_tr])
        X_tr_n, X_te_n = _norm_fit_transform(X_mix, wc_win["X"][m_te])
        for sd in seeds:
            pr, info = _train_and_predict_probs(X_tr_n, y_mix, X_te_n, arch=arch, seed=sd, sample_weights=w)
            probs_seed[sd][m_te] = pr
    return probs_seed, info


def _run_wc_loso(
    wc_win: Dict[str, Any],
    arch: str,
    seeds: Tuple[int, ...],
) -> Tuple[Dict[int, np.ndarray], Dict[str, Any]]:
    probs_seed = {sd: np.zeros(len(wc_win["y"]), dtype=np.float64) for sd in seeds}
    info: Dict[str, Any] = {}
    for _, _, te_sub in LOSO_FOLDS:
        m_te = wc_win["pids"] == te_sub
        m_tr = ~m_te
        X_tr_n, X_te_n = _norm_fit_transform(wc_win["X"][m_tr], wc_win["X"][m_te])
        for sd in seeds:
            pr, info = _train_and_predict_probs(X_tr_n, wc_win["y"][m_tr], X_te_n, arch=arch, seed=sd)
            probs_seed[sd][m_te] = pr
    return probs_seed, info


def run_fusion_and_domain_study(
    dataset_root: Path,
    sw_root: Path = Path("dataset/external/strikewatch"),
    seeds: Tuple[int, ...] = (42, 101, 2026),
    out_path: Path | None = None,
) -> Dict[str, Any]:
    torch.set_num_threads(4)
    sw_raw = load_strikewatch_segments(sw_root)
    wc_meta = load_verified_segments(dataset_root, include_holdout=False)
    assert len(wc_meta) == 12
    assert all(s["dataset_split_role"] == "TRAIN_CANDIDATE_LOSO" for s in wc_meta)

    wc_raw = [
        {
            "trial": s["trial"],
            "participant": s["participant"],
            "label": s["label"],
            "label_str": s["label_str"],
            "imu_start_s": float(s["imu_start_s"]),
            "acc_100": load_segment_signal_resampled(dataset_root, s, target_hz=100.0, channels=ACC_COLS),
            "gyr_200": load_segment_signal_resampled(dataset_root, s, target_hz=200.0, channels=GYR_COLS),
        }
        for s in wc_meta
    ]

    # Build raw windows
    sw_1s = build_segments_windows(sw_raw, "signal_100hz", 1.0, 100.0)
    sw_2s = build_segments_windows(sw_raw, "signal_100hz", 2.0, 100.0)
    wc_acc_1s = build_segments_windows(wc_raw, "acc_100", 1.0, 100.0)
    wc_acc_2s = build_segments_windows(wc_raw, "acc_100", 2.0, 100.0)
    wc_gyr_2s = build_segments_windows(wc_raw, "gyr_200", 2.0, 200.0)

    print("=== Training Baselines (EXP04_1S, EXP02_SEP, E7_GYR_2S) ===", flush=True)
    p_e7, info_e7 = _run_wc_loso(wc_gyr_2s, "1D-CNN", seeds)
    p_exp04_1s, info_exp04_1s = _run_exp04_loso(sw_1s, wc_acc_1s, "1D-CNN", seeds)

    # EXP02_SEP: Train 100% StrikeWatch, predict WC 1s
    X_sw1_n, X_wc1_n = _norm_fit_transform(sw_1s["X"], wc_acc_1s["X"])
    p_exp02_sep: Dict[int, np.ndarray] = {}
    info_sep: Dict[str, Any] = {}
    for sd in seeds:
        pr, info_sep = _train_and_predict_probs(X_sw1_n, sw_1s["y"], X_wc1_n, arch="1D-SepCNN", seed=sd)
        p_exp02_sep[sd] = pr

    # Also EXP02_CNN (SW -> WC 1D-CNN) for EXP07a clipping comparison
    p_exp02_cnn: Dict[int, np.ndarray] = {}
    for sd in seeds:
        pr, _ = _train_and_predict_probs(X_sw1_n, sw_1s["y"], X_wc1_n, arch="1D-CNN", seed=sd)
        p_exp02_cnn[sd] = pr

    # === TASK 1: Complementarity Audit on aligned causal end-times (t_end_s) ===
    comp_exp04_e7_list, comp_exp02_e7_list = [], []
    fused_08, fused_09 = {}, {}
    y_al, pids_al, trials_al = None, None, None
    for sd in seeds:
        pa04, pg, y_a, p_a, t_a, _ = align_predictions_by_end_time(
            wc_acc_1s["trials"], wc_acc_1s["t_end_s"], p_exp04_1s[sd],
            wc_gyr_2s["trials"], wc_gyr_2s["t_end_s"], p_e7[sd], wc_gyr_2s["y"], wc_gyr_2s["pids"]
        )
        pa02, _, _, _, _, _ = align_predictions_by_end_time(
            wc_acc_1s["trials"], wc_acc_1s["t_end_s"], p_exp02_sep[sd],
            wc_gyr_2s["trials"], wc_gyr_2s["t_end_s"], p_e7[sd], wc_gyr_2s["y"], wc_gyr_2s["pids"]
        )
        y_al, pids_al, trials_al = y_a, p_a, t_a
        comp_exp04_e7_list.append(compute_complementarity(y_a, pa04, pg))
        comp_exp02_e7_list.append(compute_complementarity(y_a, pa02, pg))
        fused_08[sd] = 0.5 * pa04 + 0.5 * pg
        fused_09[sd] = 0.5 * pa02 + 0.5 * pg

    def _avg_comp(lst: List[Dict[str, Any]]) -> Dict[str, Any]:
        keys = ["both_right", "both_wrong", "acc_right_gyr_wrong", "acc_wrong_gyr_right", "error_phi_corr", "oracle_upper_acc"]
        out_c = {"n_aligned": lst[0]["n_aligned"]}
        for k in keys:
            out_c[k] = round(float(np.mean([x[k] for x in lst])), 4)
        return out_c

    print("  Audit (EXP04 vs E7):", _avg_comp(comp_exp04_e7_list), flush=True)
    print("  Audit (EXP02_Sep vs E7):", _avg_comp(comp_exp02_e7_list), flush=True)

    # Also test train-only inner validation weight search (w_acc in {0.2..0.8}) for EXP08/EXP09
    w_grid = [0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8]
    fused_08_valw = {sd: np.zeros(len(y_al), dtype=np.float64) for sd in seeds}
    chosen_weights_08: Dict[str, float] = {}
    for _, tr_subs, te_sub in LOSO_FOLDS:
        ms_te = pids_al == te_sub
        ms_tr = ~ms_te
        # Pick best weight ONLY on inner training subjects (never touching te_sub)
        best_w, best_sc = 0.5, -1.0
        for w_acc in w_grid:
            f1s_inner = []
            for sd in seeds:
                pa04, pg, y_a, _, _, _ = align_predictions_by_end_time(
                    wc_acc_1s["trials"], wc_acc_1s["t_end_s"], p_exp04_1s[sd],
                    wc_gyr_2s["trials"], wc_gyr_2s["t_end_s"], p_e7[sd], wc_gyr_2s["y"], wc_gyr_2s["pids"]
                )
                p_in = w_acc * pa04[ms_tr] + (1.0 - w_acc) * pg[ms_tr]
                f1s_inner.append(_compute_metrics(y_a[ms_tr], (p_in >= 0.5).astype(np.int64))["macro_f1"])
            if float(np.mean(f1s_inner)) > best_sc:
                best_sc = float(np.mean(f1s_inner))
                best_w = w_acc
        chosen_weights_08[te_sub] = best_w
        for sd in seeds:
            pa04, pg, _, _, _, _ = align_predictions_by_end_time(
                wc_acc_1s["trials"], wc_acc_1s["t_end_s"], p_exp04_1s[sd],
                wc_gyr_2s["trials"], wc_gyr_2s["t_end_s"], p_e7[sd], wc_gyr_2s["y"], wc_gyr_2s["pids"]
            )
            fused_08_valw[sd][ms_te] = best_w * pa04[ms_te] + (1.0 - best_w) * pg[ms_te]

    # === TASK 3: Domain Shift (EXP06 HPF, EXP07 Clip +-2g, EXP10 Equal 2s Window) ===
    print("=== Running Domain Shift EXP06, EXP07, EXP10 ===", flush=True)
    # EXP06: Causal HPF Butterworth 0.5 Hz on BOTH StrikeWatch & watch_clock ACC
    sw_1s_hpf = build_segments_windows(sw_raw, "signal_100hz", 1.0, 100.0, hpf_05hz=True)
    wc_acc_1s_hpf = build_segments_windows(wc_raw, "acc_100", 1.0, 100.0, hpf_05hz=True)
    p_exp06, info_exp06 = _run_exp04_loso(sw_1s_hpf, wc_acc_1s_hpf, "1D-CNN", seeds)

    # EXP07: Simulated +-2.0g clipping on watch_clock copy (7a: zero-shot SW->WC, 7b: EXP04 SW+WC_clip)
    wc_acc_1s_clip = build_segments_windows(wc_raw, "acc_100", 1.0, 100.0, clip_abs_g=2.0)
    _, X_wc_clip_n = _norm_fit_transform(sw_1s["X"], wc_acc_1s_clip["X"])
    p_exp07a_cnn, p_exp07a_sep = {}, {}
    for sd in seeds:
        p_exp07a_cnn[sd], _ = _train_and_predict_probs(X_sw1_n, sw_1s["y"], X_wc_clip_n, arch="1D-CNN", seed=sd)
        p_exp07a_sep[sd], _ = _train_and_predict_probs(X_sw1_n, sw_1s["y"], X_wc_clip_n, arch="1D-SepCNN", seed=sd)
    p_exp07b, info_exp07b = _run_exp04_loso(sw_1s, wc_acc_1s_clip, "1D-CNN", seeds)

    # EXP10: Equal 2.0s window for ACC (EXP04_2S) & Late Fusion 2s+2s (EXP10_FUSE_2S)
    p_exp10_acc, info_exp10_acc = _run_exp04_loso(sw_2s, wc_acc_2s, "1D-CNN", seeds)
    fused_10 = {}
    for sd in seeds:
        pa10, pg, _, _, _, _ = align_predictions_by_end_time(
            wc_acc_2s["trials"], wc_acc_2s["t_end_s"], p_exp10_acc[sd],
            wc_gyr_2s["trials"], wc_gyr_2s["t_end_s"], p_e7[sd], wc_gyr_2s["y"], wc_gyr_2s["pids"]
        )
        fused_10[sd] = 0.5 * pa10 + 0.5 * pg

    # Summarize all models cleanly
    dual_08_info = {
        "params": info_exp04_1s["params"] + info_e7["params"],
        "fp32_kb": round(info_exp04_1s["fp32_kb"] + info_e7["fp32_kb"], 2),
        "int8_est_kb": round(info_exp04_1s["int8_est_kb"] + info_e7["int8_est_kb"], 2),
        "macs": info_exp04_1s["macs"] + info_e7["macs"],  # per 1s tick
    }
    dual_09_info = {
        "params": info_sep["params"] + info_e7["params"],
        "fp32_kb": round(info_sep["fp32_kb"] + info_e7["fp32_kb"], 2),
        "int8_est_kb": round(info_sep["int8_est_kb"] + info_e7["int8_est_kb"], 2),
        "macs": info_sep["macs"] + info_e7["macs"],
    }
    dual_10_info = {
        "params": info_exp10_acc["params"] + info_e7["params"],
        "fp32_kb": round(info_exp10_acc["fp32_kb"] + info_e7["fp32_kb"], 2),
        "int8_est_kb": round(info_exp10_acc["int8_est_kb"] + info_e7["int8_est_kb"], 2),
        "macs": info_exp10_acc["macs"] + info_e7["macs"],
    }

    summaries = {
        "BASE_EXP04_ACC_1S": _eval_prob_predictions(p_exp04_1s, wc_acc_1s["y"], wc_acc_1s["pids"], wc_acc_1s["trials"], info_exp04_1s),
        "BASE_EXP02_SEP_ACC_1S": _eval_prob_predictions(p_exp02_sep, wc_acc_1s["y"], wc_acc_1s["pids"], wc_acc_1s["trials"], info_sep),
        "BASE_EXP02_CNN_ACC_1S": _eval_prob_predictions(p_exp02_cnn, wc_acc_1s["y"], wc_acc_1s["pids"], wc_acc_1s["trials"], info_exp04_1s),
        "BASE_E7_GYR_2S": _eval_prob_predictions(p_e7, wc_gyr_2s["y"], wc_gyr_2s["pids"], wc_gyr_2s["trials"], info_e7),
        "EXP08_FUSE_50_50": _eval_prob_predictions(fused_08, y_al, pids_al, trials_al, dual_08_info),
        "EXP08_FUSE_TRAINVAL_W": {**_eval_prob_predictions(fused_08_valw, y_al, pids_al, trials_al, dual_08_info), "chosen_weights": chosen_weights_08},
        "EXP09_FUSE_50_50": _eval_prob_predictions(fused_09, y_al, pids_al, trials_al, dual_09_info),
        "EXP06_HPF_EXP04_1S": _eval_prob_predictions(p_exp06, wc_acc_1s_hpf["y"], wc_acc_1s_hpf["pids"], wc_acc_1s_hpf["trials"], info_exp06),
        "EXP07a_CLIP2G_SW_CNN": _eval_prob_predictions(p_exp07a_cnn, wc_acc_1s_clip["y"], wc_acc_1s_clip["pids"], wc_acc_1s_clip["trials"], info_exp04_1s),
        "EXP07a_CLIP2G_SW_SEP": _eval_prob_predictions(p_exp07a_sep, wc_acc_1s_clip["y"], wc_acc_1s_clip["pids"], wc_acc_1s_clip["trials"], info_sep),
        "EXP07b_CLIP2G_EXP04_1S": _eval_prob_predictions(p_exp07b, wc_acc_1s_clip["y"], wc_acc_1s_clip["pids"], wc_acc_1s_clip["trials"], info_exp07b),
        "EXP10_ACC_2S": _eval_prob_predictions(p_exp10_acc, wc_acc_2s["y"], wc_acc_2s["pids"], wc_acc_2s["trials"], info_exp10_acc),
        "EXP10_FUSE_2S_2S": _eval_prob_predictions(fused_10, y_al, pids_al, trials_al, dual_10_info),
    }

    for k, v in summaries.items():
        print(
            f"[{k:23s}] FoldF1={v['f1_mean_folds']:.4f}+-{v['f1_std_folds']:.4f} PoolF1={v['pooled_macro_f1']:.4f} "
            f"Bal={v['bal_acc_mean_folds']:.4f} Min={v['min_f1']:.4f} ({v['f1_by_subject']}) "
            f"Sess={v['session_correct']}/{v['session_total']}({v['session_acc']:.3f}) ECE={v['ece']:.4f}",
            flush=True,
        )

    out = {
        "seeds": list(seeds),
        "n_acc_1s_windows": int(len(wc_acc_1s["y"])),
        "n_aligned_2s_windows": int(len(y_al)),
        "audit_complementarity": {
            "EXP04_1S_vs_E7_2S": _avg_comp(comp_exp04_e7_list),
            "EXP02_SEP_1S_vs_E7_2S": _avg_comp(comp_exp02_e7_list),
        },
        "models": summaries,
    }
    if out_path is not None:
        out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Complementarity Audit, Late Fusion & Domain Shift Study")
    p.add_argument("--dataset-root", type=Path, default=Path("dataset"))
    p.add_argument("--sw-root", type=Path, default=Path("dataset/external/strikewatch"))
    p.add_argument("--out", type=Path, default=Path("dataset/annotations/fusion_domain_results.json"))
    args = p.parse_args()
    run_fusion_and_domain_study(args.dataset_root, sw_root=args.sw_root, out_path=args.out)
