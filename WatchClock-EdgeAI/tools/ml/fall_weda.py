"""TASK 2 — WEDA-FALL Audit, BMI260 Portability & Event-Level Fall Baselines.

Implements:
1. Clean causal 50 Hz loader with timestamp sanitization (dt<=0 fix) and
   gyro/accel alignment + unit conversion (m/s^2 -> g, rad/s -> dps).
2. Axis-agnostic DSP + FSM detector (free-fall/impact, posture delta, stillness).
3. Lightweight TinyML1DCNN @ 50 Hz (CNN-only sliding vs FSM+CNN gated).
4. Strict Subject-LOSO evaluation (14 Young LOSO + unseen Elder ADLs) and
   zero-leakage external FP/hr check on Watch_clock Dataset V1 (raw +-8g & +-4g).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from scipy.signal import butter, sosfilt, sosfilt_zi, sosfreqz
from sklearn.linear_model import LogisticRegression
import torch
import torch.nn as nn

from .dataset_v1 import ACC_COLS, GYR_COLS, load_verified_segments
from .final_eval import apply_causal_lowpass_42hz, load_segment_signal_causal
from .models import TinyML1DCNN, count_model_params, estimate_cnn_macs
from .run_baseline import set_global_seed


def _sanitize_and_resample_50hz(
    t_a: np.ndarray,
    a_g: np.ndarray,
    t_g: np.ndarray,
    g_dps: np.ndarray,
    fs: float = 50.0,
) -> Tuple[np.ndarray, np.ndarray]:
    """Deduplicate non-monotonic timestamps and causally ZOH-align accel+gyro onto 50 Hz."""
    def _mono(t: np.ndarray, x: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
        keep = [0]
        last = float(t[0])
        for i in range(1, len(t)):
            if float(t[i]) > last + 1e-6:
                keep.append(i)
                last = float(t[i])
        return t[keep], x[keep]

    ta_m, a_m = _mono(t_a, a_g)
    tg_m, g_m = _mono(t_g, g_dps)
    t0 = max(float(ta_m[0]), float(tg_m[0]))
    t1 = min(float(ta_m[-1]), float(tg_m[-1]))
    dt = 1.0 / fs
    t_grid = np.arange(t0, t1 + 1e-9, dt, dtype=np.float64)
    ia = np.clip(np.searchsorted(ta_m, t_grid, side="right") - 1, 0, len(ta_m) - 1)
    ig = np.clip(np.searchsorted(tg_m, t_grid, side="right") - 1, 0, len(tg_m) - 1)
    sig6 = np.concatenate([a_m[ia], g_m[ig]], axis=1).astype(np.float32)
    return t_grid, sig6


def load_weda_fall_trials(
    weda_root: Path = Path("dataset/external/weda_fall"),
    clip_gyr_dps: Optional[float] = 1000.0,
) -> List[Dict[str, Any]]:
    """Load all 969 WEDA-FALL 50Hz trials aligned to common causal 50Hz grid."""
    ds_dir = Path(weda_root) / "dataset"
    ft_df = pd.read_csv(ds_dir / "fall_timestamps.csv").set_index("filename")
    f50 = ds_dir / "50Hz"
    trials: List[Dict[str, Any]] = []

    acc_files = sorted(p for p in f50.glob("*/*_accel.csv") if not p.name.endswith("_vertical_accel.csv"))
    for af in acc_files:
        act = af.parent.name
        stem = af.name[:-10]
        uid = int(stem.split("_")[0][1:])
        key = f"{act}/{stem}"
        is_fall = int(act.startswith("F"))
        df_a = pd.read_csv(af)
        df_g = pd.read_csv(af.with_name(stem + "_gyro.csv"))

        t_a = df_a.iloc[:, 0].to_numpy(dtype=np.float64)
        a_g = df_a.iloc[:, 1:4].to_numpy(dtype=np.float64) / 9.80665
        t_g = df_g.iloc[:, 0].to_numpy(dtype=np.float64)
        g_dps = df_g.iloc[:, 1:4].to_numpy(dtype=np.float64) * (180.0 / np.pi)
        if clip_gyr_dps is not None:
            g_dps = np.clip(g_dps, -float(clip_gyr_dps), float(clip_gyr_dps))

        t_grid, sig6 = _sanitize_and_resample_50hz(t_a, a_g, t_g, g_dps, fs=50.0)
        f_start = float(ft_df.loc[key, "start_time"]) if is_fall and key in ft_df.index else None
        f_end = float(ft_df.loc[key, "end_time"]) if is_fall and key in ft_df.index else None
        max_gap_a = float(np.max(np.diff(t_a))) if len(t_a) > 1 else 0.0
        clipped_4g = bool(np.any(np.abs(a_g) >= 3.98))
        trials.append({
            "key": key,
            "activity": act,
            "user_id": uid,
            "group": "YOUNG" if uid < 20 else "ELDER",
            "is_fall": is_fall,
            "fall_start_s": f_start,
            "fall_end_s": f_end,
            "t_grid": t_grid,
            "sig6": sig6,
            "dur_s": float(t_grid[-1] - t_grid[0]) if len(t_grid) > 1 else 0.0,
            "has_gap_gt_250ms": max_gap_a > 0.25,
            "clipped_4g": clipped_4g,
        })
    return trials


def extract_invariant_4ch(sig6: np.ndarray, fs: float = 50.0) -> np.ndarray:
    """
    Causal rotation-invariant 4-channel stream @ 50 Hz:
      ch0: ||a|| (g)
      ch1: ||w|| / 250.0 (normalized rotational energy)
      ch2: jerk d(||a||)/dt scaled (/ 20.0)
      ch3: 1 - cos(theta(g_inst_lpf, g_slow_2s)) [0..2], captures posture tilt invariant to sensor axes!
    Strictly causal (only uses past samples).
    """
    acc = sig6[:, :3].astype(np.float64)
    gyr = sig6[:, 3:6].astype(np.float64)
    amag = np.linalg.norm(acc, axis=1)
    gmag = np.linalg.norm(gyr, axis=1)
    jerk = np.zeros_like(amag)
    jerk[1:] = np.diff(amag) * fs

    # Fast gravity estimate (tau ~ 0.35s) vs slow reference (tau ~ 2.0s)
    alpha_f = 1.0 / (1.0 + 0.35 * fs)
    alpha_s = 1.0 / (1.0 + 2.0 * fs)
    gf = np.empty_like(acc)
    gs = np.empty_like(acc)
    gf[0] = acc[0]
    gs[0] = acc[0]
    for i in range(1, len(acc)):
        gf[i] = (1.0 - alpha_f) * gf[i - 1] + alpha_f * acc[i]
        # Slow pre-event gravity reference updates slowly
        gs[i] = (1.0 - alpha_s) * gs[i - 1] + alpha_s * acc[i]
    nf = np.maximum(1e-3, np.linalg.norm(gf, axis=1))
    ns = np.maximum(1e-3, np.linalg.norm(gs, axis=1))
    cos_d = np.clip(np.sum(gf * gs, axis=1) / (nf * ns), -1.0, 1.0)
    tilt = 1.0 - cos_d
    out = np.stack([amag, gmag / 250.0, np.clip(jerk / 20.0, -5.0, 5.0), tilt], axis=1)
    return out.astype(np.float32)


def run_fsm_stage1_and_dsp(
    t_grid: np.ndarray,
    sig6: np.ndarray,
    fs: float = 50.0,
    gate_imp_g: float = 2.0,
    dsp_imp_g: float = 2.25,
    dsp_still_std_g: float = 0.42,
    dsp_tilt_deg: float = 35.0,
    dsp_gyr_dps: float = 160.0,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Causal FSM on 50 Hz IMU stream:
    - Stage-1 Gate triggers an impact candidate at peak over [t0, t0+0.3s] when ||a|| >= gate_imp_g (2.5s cooldown).
    - After 2.2s post-impact observation [t_imp+0.7s, t_imp+2.2s], evaluates DSP-only decision.
    Returns (gate_candidates, dsp_alerts).
    """
    acc = sig6[:, :3].astype(np.float64)
    gyr = sig6[:, 3:6].astype(np.float64)
    amag = np.linalg.norm(acc, axis=1)
    gmag = np.linalg.norm(gyr, axis=1)
    n = len(amag)
    n_pre = int(round(1.5 * fs))
    n_post = int(round(2.2 * fs))
    n_cool = int(round(2.5 * fs))
    n_peak_look = int(round(0.30 * fs))

    candidates: List[Dict[str, Any]] = []
    dsp_alerts: List[Dict[str, Any]] = []
    i = 1
    while i < n:
        if amag[i] >= gate_imp_g:
            end_look = min(n, i + n_peak_look)
            pk_rel = int(np.argmax(amag[i:end_look]))
            idx_imp = i + pk_rel
            # Confirm index happens at min(n-1, idx_imp + n_post)
            idx_confirm = min(n - 1, idx_imp + n_post)
            t_imp = float(t_grid[idx_imp])
            t_confirm = float(t_grid[idx_confirm])

            # Compute causal pre-impact and post-impact physics up to idx_confirm
            pre_s = max(0, idx_imp - n_pre)
            pre_g_end = max(pre_s + 1, idx_imp - int(0.4 * fs))
            post_s = min(n - 1, idx_imp + int(0.7 * fs))
            post_e = min(n, idx_imp + n_post + 1)

            pre_vec = np.mean(acc[pre_s:pre_g_end], axis=0)
            post_vec = np.mean(acc[post_s:post_e], axis=0) if post_e > post_s else acc[idx_confirm]
            c_th = np.clip(
                np.dot(pre_vec, post_vec) / max(1e-5, np.linalg.norm(pre_vec) * np.linalg.norm(post_vec)),
                -1.0,
                1.0,
            )
            deg_change = float(np.degrees(np.arccos(c_th)))
            post_std = float(np.std(amag[post_s:post_e])) if (post_e - post_s) >= 10 else float(np.std(amag[idx_imp:n]))
            pre_std = float(np.std(amag[pre_s:pre_g_end])) if (pre_g_end - pre_s) >= 5 else 0.0
            post_gyr_rms = float(np.sqrt(np.mean(gmag[post_s:post_e] ** 2))) if (post_e - post_s) >= 10 else float(np.sqrt(np.mean(gmag[idx_imp:n] ** 2)))

            # Causal periodicity check over [pre_s..idx_confirm] at stride lags [0.24s..0.80s]
            seg_a = amag[pre_s : idx_confirm + 1]
            per_ratio = 0.0
            if len(seg_a) >= int(1.6 * fs):
                ac = seg_a - float(np.mean(seg_a))
                e0 = float(np.dot(ac, ac))
                if e0 > 1e-4:
                    l_min = max(4, int(round(0.24 * fs)))
                    l_max = min(len(ac) // 2, int(round(0.80 * fs)))
                    best_r = 0.0
                    for lag in range(l_min, l_max + 1):
                        r = float(np.dot(ac[:-lag], ac[lag:]) / e0)
                        if r > best_r:
                            best_r = r
                    per_ratio = float(np.clip(best_r, 0.0, 1.0))

            peak_a = float(amag[idx_imp])
            peak_g = float(np.max(gmag[max(0, idx_imp - 15) : min(n, idx_imp + 15)]))
            min_pre_a = float(np.min(amag[max(0, idx_imp - int(0.8 * fs)) : idx_imp + 1]))

            cand = {
                "idx_imp": int(idx_imp),
                "idx_confirm": int(idx_confirm),
                "t_imp": t_imp,
                "t_confirm": t_confirm,
                "peak_a_g": peak_a,
                "min_pre_g": min_pre_a,
                "peak_g_dps": peak_g,
                "pre_std_g": pre_std,
                "post_std_g": post_std,
                "post_gyr_rms_dps": post_gyr_rms,
                "periodicity_ratio": per_ratio,
                "deg_change": deg_change,
            }
            candidates.append(cand)
            if peak_a >= dsp_imp_g and post_std <= dsp_still_std_g and (deg_change >= dsp_tilt_deg or peak_g >= dsp_gyr_dps):
                dsp_alerts.append(cand)
            i = idx_imp + n_cool
        else:
            i += 1
    return candidates, dsp_alerts


def _slice_event_window_4ch(ch4: np.ndarray, idx_center: int, win_len: int = 200, pre_len: int = 75) -> np.ndarray:
    """Extract [idx_center - pre_len, idx_center - pre_len + win_len) zero/edge padded at ends."""
    s = idx_center - pre_len
    e = s + win_len
    pad_l = max(0, -s)
    pad_r = max(0, e - len(ch4))
    core = ch4[max(0, s) : min(len(ch4), e)]
    if pad_l > 0 or pad_r > 0:
        core = np.pad(core, ((pad_l, pad_r), (0, 0)), mode="edge")
    return core.astype(np.float32)


def _dedup_event_alerts(alerts: List[Dict[str, Any]], cooldown_s: float) -> List[Dict[str, Any]]:
    """Suppress duplicate fall confirmations within cooldown_s after an emitted alert."""
    if cooldown_s <= 0.0 or len(alerts) <= 1:
        return list(alerts)
    kept: List[Dict[str, Any]] = []
    last_t = -1e9
    for a in sorted(alerts, key=lambda x: float(x["t_confirm"])):
        tc = float(a["t_confirm"])
        if (tc - last_t) >= cooldown_s:
            kept.append(a)
            last_t = tc
    return kept


def _cluster_cnn_sliding_events(
    t_grid: np.ndarray,
    probs: np.ndarray,
    win_ends: np.ndarray,
    thresh: float = 0.5,
    cooldown_s: float = 2.5,
) -> List[Dict[str, Any]]:
    """Cluster consecutive sliding positive detections (cooldown 2.5s) into event detections."""
    alerts: List[Dict[str, Any]] = []
    last_t = -1e9
    for idx_e, p in zip(win_ends, probs):
        if p >= thresh:
            tc = float(t_grid[idx_e])
            if tc - last_t >= cooldown_s:
                alerts.append({"t_imp": tc - 2.0, "t_confirm": tc, "prob": float(p)})
                last_t = tc
    return alerts


def evaluate_event_predictions(
    trials: List[Dict[str, Any]],
    preds_by_key: Dict[str, List[Dict[str, Any]]],
    use_t_key: str = "t_imp",
) -> Dict[str, Any]:
    """Compute strict event-level Sensitivity, Specificity, Precision, F1, FP/hr, and Latency."""
    tp = fn = fp = tn = 0
    fp_young = fp_elder = 0
    adl_sec_total = adl_sec_y = adl_sec_e = 0.0
    latencies_after_start: List[float] = []
    latencies_after_imp: List[float] = []
    misses_by_act: Dict[str, int] = {}

    for tr in trials:
        k = tr["key"]
        dets = preds_by_key.get(k, [])
        if tr["is_fall"] == 1:
            st, en = float(tr["fall_start_s"]), float(tr["fall_end_s"])
            matched = False
            for d in dets:
                t_check = float(d["t_imp"]) if use_t_key == "t_imp" else float(d["t_confirm"])
                # Allow detection from fall start -0.5s up to fall_end + 3.0s (covers 2.2-2.5s post-impact confirm)
                if (st - 0.5) <= float(d["t_imp"]) <= (en + 1.0) or (st <= t_check <= en + 3.0):
                    if not matched:
                        tp += 1
                        matched = True
                        latencies_after_start.append(float(d["t_confirm"]) - st)
                        latencies_after_imp.append(float(d["t_confirm"]) - float(d["t_imp"]))
                    else:
                        fp += 1
                else:
                    fp += 1
            if not matched:
                fn += 1
                misses_by_act[tr["activity"]] = misses_by_act.get(tr["activity"], 0) + 1
        else:
            adl_sec_total += tr["dur_s"]
            if tr["group"] == "YOUNG":
                adl_sec_y += tr["dur_s"]
            else:
                adl_sec_e += tr["dur_s"]
            if len(dets) == 0:
                tn += 1
            else:
                fp += len(dets)
                if tr["group"] == "YOUNG":
                    fp_young += len(dets)
                else:
                    fp_elder += len(dets)

    n_fall = sum(1 for t in trials if t["is_fall"] == 1)
    n_adl = sum(1 for t in trials if t["is_fall"] == 0)
    sens = tp / max(1, n_fall)
    spec = tn / max(1, n_adl)
    prec = tp / max(1, tp + fp)
    f1 = (2.0 * prec * sens / (prec + sens)) if (prec + sens) > 0 else 0.0
    adl_hr = adl_sec_total / 3600.0
    return {
        "n_fall_trials": n_fall,
        "n_adl_trials": n_adl,
        "tp": int(tp),
        "fn": int(fn),
        "fp": int(fp),
        "fp_young_adl": int(fp_young),
        "fp_elder_adl": int(fp_elder),
        "tn_trials": int(tn),
        "sensitivity": round(sens, 4),
        "specificity_trial": round(spec, 4),
        "precision": round(prec, 4),
        "event_f1": round(f1, 4),
        "adl_hours": round(adl_hr, 3),
        "fp_per_hour_adl": round(fp / max(1e-6, adl_hr), 2),
        "fp_per_hour_young": round(fp_young / max(1e-6, adl_sec_y / 3600.0), 2) if adl_sec_y > 0 else 0.0,
        "fp_per_hour_elder": round(fp_elder / max(1e-6, adl_sec_e / 3600.0), 2) if adl_sec_e > 0 else 0.0,
        "latency_after_impact_med_s": round(float(np.median(latencies_after_imp)), 2) if latencies_after_imp else None,
        "latency_after_fall_start_med_s": round(float(np.median(latencies_after_start)), 2) if latencies_after_start else None,
        "misses_by_fall_type": dict(sorted(misses_by_act.items())),
    }


def _train_fall_cnn(X_tr: np.ndarray, y_tr: np.ndarray, seed: int = 42, epochs: int = 18) -> Tuple[nn.Module, np.ndarray, np.ndarray]:
    set_global_seed(seed)
    mdl = TinyML1DCNN(in_channels=int(X_tr.shape[2]), num_classes=2)
    mean = X_tr.mean(axis=(0, 1), keepdims=True).astype(np.float32)
    std = np.maximum(1e-5, X_tr.std(axis=(0, 1), keepdims=True)).astype(np.float32)
    Xn = np.transpose((X_tr - mean) / std, (0, 2, 1))

    cnts = np.bincount(y_tr, minlength=2).astype(np.float32)
    cw = cnts.sum() / np.maximum(1.0, 2.0 * cnts)
    crit = nn.CrossEntropyLoss(weight=torch.from_numpy(cw))
    opt = torch.optim.AdamW(mdl.parameters(), lr=1.5e-3, weight_decay=1e-4)

    xt = torch.from_numpy(Xn).float()
    yt = torch.from_numpy(y_tr).long()
    bs = 256 if len(xt) > 2000 else 64
    mdl.train()
    for _ in range(epochs):
        perm = torch.randperm(len(xt))
        for idx in perm.split(bs):
            opt.zero_grad()
            loss = crit(mdl(xt[idx]), yt[idx])
            loss.backward()
            opt.step()
    mdl.eval()
    return mdl, mean, std


def _predict_fall_cnn(mdl: nn.Module, mean: np.ndarray, std: np.ndarray, X: np.ndarray) -> np.ndarray:
    if len(X) == 0:
        return np.zeros(0, dtype=np.float64)
    Xn = np.transpose((X - mean) / std, (0, 2, 1))
    with torch.no_grad():
        logits = mdl(torch.from_numpy(Xn).float())
        return torch.softmax(logits, dim=1)[:, 1].numpy().astype(np.float64)


def run_weda_fall_benchmark(
    weda_root: Path = Path("dataset/external/weda_fall"),
    dataset_root: Path = Path("dataset"),
    out_path: Optional[Path] = Path("dataset/annotations/weda_fall_results.json"),
    seed: int = 42,
) -> Dict[str, Any]:
    torch.set_num_threads(4)
    trials = load_weda_fall_trials(weda_root, clip_gyr_dps=1000.0)
    assert len(trials) == 969

    # Precompute invariant 4ch features, FSM Stage-1 candidates, DSP alerts, and sliding 4s windows
    slide_win = 200  # 4.0s @ 50Hz
    slide_step = 25  # 0.5s stride @ 50Hz
    gate_preds: Dict[str, List[Dict[str, Any]]] = {}
    dsp_preds: Dict[str, List[Dict[str, Any]]] = {}
    total_slide_windows = 0
    total_gate_candidates = 0
    trial_cache: Dict[str, Dict[str, Any]] = {}

    for tr in trials:
        k = tr["key"]
        ch4 = extract_invariant_4ch(tr["sig6"], fs=50.0)
        cands, d_alerts = run_fsm_stage1_and_dsp(tr["t_grid"], tr["sig6"], fs=50.0)
        gate_preds[k] = cands
        dsp_preds[k] = d_alerts
        total_gate_candidates += len(cands)

        # Build FSM-triggered windows (4.0s = [t_imp-1.5s, t_imp+2.5s]) + labels
        c_wins, c_labels = [], []
        for c in cands:
            c_wins.append(_slice_event_window_4ch(ch4, c["idx_imp"], win_len=200, pre_len=75))
            if tr["is_fall"] == 1:
                st, en = float(tr["fall_start_s"]), float(tr["fall_end_s"])
                c_labels.append(1 if (st - 0.5) <= c["t_imp"] <= (en + 1.0) else 0)
            else:
                c_labels.append(0)

        # Build causal sliding windows [end-200 : end]
        s_wins, s_labels, s_ends = [], [], []
        for end_idx in range(slide_win, len(ch4) + 1, slide_step):
            s_wins.append(ch4[end_idx - slide_win : end_idx])
            s_ends.append(end_idx - 1)
            if tr["is_fall"] == 1:
                tc = float(tr["t_grid"][end_idx - 1])
                st, en = float(tr["fall_start_s"]), float(tr["fall_end_s"])
                # Window confirms fall if fall impact interval overlaps [tc-3.0s, tc-1.0s]
                s_labels.append(1 if (st <= tc - 0.5 and en >= tc - 3.5) else 0)
            else:
                s_labels.append(0)
        # Ensure at least 1 window anchored on peak if fall trial very short
        total_slide_windows += len(s_wins)

        # Ground-truth centered window for Fall training even if Stage-1 gate missed
        gt_win = None
        if tr["is_fall"] == 1:
            mid_t = 0.5 * (float(tr["fall_start_s"]) + float(tr["fall_end_s"]))
            mid_idx = int(np.argmin(np.abs(tr["t_grid"] - mid_t)))
            gt_win = _slice_event_window_4ch(ch4, mid_idx, win_len=200, pre_len=75)

        trial_cache[k] = {
            "ch4": ch4,
            "cand_X": np.stack(c_wins, axis=0) if c_wins else np.zeros((0, 200, 4), dtype=np.float32),
            "cand_y": np.asarray(c_labels, dtype=np.int64),
            "slide_X": np.stack(s_wins, axis=0) if s_wins else np.zeros((0, 200, 4), dtype=np.float32),
            "slide_y": np.asarray(s_labels, dtype=np.int64),
            "slide_ends": np.asarray(s_ends, dtype=np.int64),
            "gt_win": gt_win,
        }

    # Baseline 1: DSP-only event evaluation
    res_stage1_gate = evaluate_event_predictions(trials, gate_preds)
    res_dsp_only = evaluate_event_predictions(trials, dsp_preds)

    # Subject-disjoint LOSO (14 Young users held out 1-by-1; Elder U21..U31 strictly unseen in Test!)
    young_uids = sorted({t["user_id"] for t in trials if t["group"] == "YOUNG"})
    elder_uids = sorted({t["user_id"] for t in trials if t["group"] == "ELDER"})
    elder_assign = {uid: young_uids[idx % len(young_uids)] for idx, uid in enumerate(elder_uids)}

    cnn_only_preds: Dict[str, List[Dict[str, Any]]] = {}
    fsm_cnn_preds: Dict[str, List[Dict[str, Any]]] = {}
    fsm_cnn_055_preds: Dict[str, List[Dict[str, Any]]] = {}
    fsm_cnn_065_preds: Dict[str, List[Dict[str, Any]]] = {}
    fsm_cnn_soft_preds: Dict[str, List[Dict[str, Any]]] = {}
    fsm_cnn_soft_phys_preds: Dict[str, List[Dict[str, Any]]] = {}

    def _soft_features(cands_list: List[Dict[str, Any]], probs: np.ndarray) -> np.ndarray:
        pr_clip = np.clip(probs, 1e-4, 1.0 - 1e-4)
        logits = np.log(pr_clip / (1.0 - pr_clip))
        p_std = np.asarray([c["post_std_g"] for c in cands_list], dtype=np.float64)
        deg = np.asarray([min(180.0, c["deg_change"]) / 90.0 for c in cands_list], dtype=np.float64)
        return np.stack([logits, p_std, deg], axis=1)

    def _physics_features(cands_list: List[Dict[str, Any]], probs: np.ndarray) -> np.ndarray:
        pr_clip = np.clip(probs, 1e-4, 1.0 - 1e-4)
        logits = np.log(pr_clip / (1.0 - pr_clip))
        return np.stack(
            [
                logits,
                np.asarray([c["post_std_g"] for c in cands_list], dtype=np.float64),
                np.asarray([c["pre_std_g"] for c in cands_list], dtype=np.float64),
                np.asarray([min(500.0, c["post_gyr_rms_dps"]) / 200.0 for c in cands_list], dtype=np.float64),
                np.asarray([c["periodicity_ratio"] for c in cands_list], dtype=np.float64),
                np.asarray([min(180.0, c["deg_change"]) / 90.0 for c in cands_list], dtype=np.float64),
                np.asarray([c["min_pre_g"] for c in cands_list], dtype=np.float64),
            ],
            axis=1,
        )

    for te_uid in young_uids:
        te_elder_set = {eu for eu, mapped in elder_assign.items() if mapped == te_uid}
        tr_young_uids = [u for u in young_uids if u != te_uid]
        tr_trials = [t for t in trials if t["group"] == "YOUNG" and t["user_id"] != te_uid]
        te_trials = [t for t in trials if (t["user_id"] == te_uid or t["user_id"] in te_elder_set)]

        # 1) Train FSM+CNN classifier on Stage-1 candidates (+ GT fall window fallback) of TRAIN Young users
        x_fsm_l, y_fsm_l = [], []
        x_sl_l, y_sl_l = [], []
        for tr in tr_trials:
            tc = trial_cache[tr["key"]]
            if len(tc["cand_X"]) > 0:
                x_fsm_l.append(tc["cand_X"])
                y_fsm_l.append(tc["cand_y"])
            if tr["is_fall"] == 1 and tc["gt_win"] is not None:
                x_fsm_l.append(tc["gt_win"][None, ...])
                y_fsm_l.append(np.asarray([1], dtype=np.int64))
            if len(tc["slide_X"]) > 0:
                x_sl_l.append(tc["slide_X"])
                y_sl_l.append(tc["slide_y"])

        mdl_fsm, mn_f, st_f = _train_fall_cnn(np.concatenate(x_fsm_l, axis=0), np.concatenate(y_fsm_l), seed=seed, epochs=22)
        mdl_sl, mn_s, st_s = _train_fall_cnn(np.concatenate(x_sl_l, axis=0), np.concatenate(y_sl_l), seed=seed, epochs=15)

        # Inner 3-split OOF within TRAIN Young subjects ONLY to fit soft heads strictly on train
        oof_feat_l, oof_phys_l, oof_y_l = [], [], []
        for grp in range(3):
            in_val = set(tr_young_uids[grp::3])
            xi, yi = [], []
            for tr in tr_trials:
                if tr["user_id"] in in_val:
                    continue
                tc = trial_cache[tr["key"]]
                if len(tc["cand_X"]) > 0:
                    xi.append(tc["cand_X"]); yi.append(tc["cand_y"])
                if tr["is_fall"] == 1 and tc["gt_win"] is not None:
                    xi.append(tc["gt_win"][None, ...]); yi.append(np.asarray([1], dtype=np.int64))
            m_in, mn_in, st_in = _train_fall_cnn(np.concatenate(xi, axis=0), np.concatenate(yi), seed=seed, epochs=18)
            for tr in tr_trials:
                if tr["user_id"] not in in_val:
                    continue
                tc = trial_cache[tr["key"]]
                cands_tr = gate_preds[tr["key"]]
                if cands_tr:
                    p_in = _predict_fall_cnn(m_in, mn_in, st_in, tc["cand_X"])
                    oof_feat_l.append(_soft_features(cands_tr, p_in))
                    oof_phys_l.append(_physics_features(cands_tr, p_in))
                    oof_y_l.append(tc["cand_y"])
        y_oof_all = np.concatenate(oof_y_l)
        soft_clf = LogisticRegression(class_weight="balanced", max_iter=300, random_state=seed)
        soft_clf.fit(np.concatenate(oof_feat_l, axis=0), y_oof_all)
        soft_phys_clf = LogisticRegression(class_weight="balanced", max_iter=400, random_state=seed)
        soft_phys_clf.fit(np.concatenate(oof_phys_l, axis=0), y_oof_all)
        print(f"  [WEDA LOSO] fold U{te_uid:02d} done (cand={len(y_fsm_l)}, soft_coef={np.round(soft_clf.coef_[0],2).tolist()}, phys_coef={np.round(soft_phys_clf.coef_[0],2).tolist()})", flush=True)

        for tr in te_trials:
            k = tr["key"]
            tc = trial_cache[k]
            if len(tc["cand_X"]) > 0:
                pf = _predict_fall_cnn(mdl_fsm, mn_f, st_f, tc["cand_X"])
                cands_k = gate_preds[k]
                fsm_cnn_preds[k] = [c for c, pr in zip(cands_k, pf) if pr >= 0.5]
                fsm_cnn_055_preds[k] = [c for c, pr in zip(cands_k, pf) if pr >= 0.5 and c["post_std_g"] <= 0.55]
                fsm_cnn_065_preds[k] = [c for c, pr in zip(cands_k, pf) if pr >= 0.5 and c["post_std_g"] <= 0.65]
                p_soft = soft_clf.predict_proba(_soft_features(cands_k, pf))[:, 1]
                fsm_cnn_soft_preds[k] = [c for c, ps in zip(cands_k, p_soft) if ps >= 0.5]
                p_phys = soft_phys_clf.predict_proba(_physics_features(cands_k, pf))[:, 1]
                fsm_cnn_soft_phys_preds[k] = [c for c, ps in zip(cands_k, p_phys) if ps >= 0.5]
            else:
                fsm_cnn_preds[k] = []
                fsm_cnn_055_preds[k] = []
                fsm_cnn_065_preds[k] = []
                fsm_cnn_soft_preds[k] = []
                fsm_cnn_soft_phys_preds[k] = []

            if len(tc["slide_X"]) > 0:
                ps = _predict_fall_cnn(mdl_sl, mn_s, st_s, tc["slide_X"])
                cnn_only_preds[k] = _cluster_cnn_sliding_events(tr["t_grid"], ps, tc["slide_ends"], thresh=0.5, cooldown_s=2.5)
            else:
                cnn_only_preds[k] = []

    res_cnn_only = evaluate_event_predictions(trials, cnn_only_preds, use_t_key="t_confirm")
    res_fsm_cnn = evaluate_event_predictions(trials, fsm_cnn_preds, use_t_key="t_imp")
    res_fsm_055 = evaluate_event_predictions(trials, fsm_cnn_055_preds, use_t_key="t_imp")
    res_fsm_065 = evaluate_event_predictions(trials, fsm_cnn_065_preds, use_t_key="t_imp")
    res_fsm_soft = evaluate_event_predictions(trials, fsm_cnn_soft_preds, use_t_key="t_imp")
    res_fsm_phys = evaluate_event_predictions(trials, fsm_cnn_soft_phys_preds, use_t_key="t_imp")

    dedup_audit: Dict[str, Any] = {}
    for label_d, pmap in (("SOFT_MOTION", fsm_cnn_soft_preds), ("SOFT_PHYSICS", fsm_cnn_soft_phys_preds), ("GATE_065G", fsm_cnn_065_preds)):
        dedup_audit[label_d] = {
            f"cooldown_{int(cd)}s": evaluate_event_predictions(
                trials, {k: _dedup_event_alerts(v, cd) for k, v in pmap.items()}, use_t_key="t_imp"
            )
            for cd in (2.5, 5.0, 8.0, 10.0)
        }

    # Audit gap/clipping impact on LOSO sensitivity & FP + test GYR +-1000 dps effect
    gap_trials = [t for t in trials if t["has_gap_gt_250ms"]]
    clean_trials = [t for t in trials if not t["has_gap_gt_250ms"]]
    clip_fall_trials = [t for t in trials if t["is_fall"] == 1 and t["clipped_4g"]]
    noclip_fall_trials = [t for t in trials if t["is_fall"] == 1 and not t["clipped_4g"]]
    audit_slices = {
        "gap_gt_250ms_trials": evaluate_event_predictions(gap_trials, fsm_cnn_065_preds, use_t_key="t_imp") if gap_trials else {},
        "clean_no_gap_trials": evaluate_event_predictions(clean_trials, fsm_cnn_065_preds, use_t_key="t_imp") if clean_trials else {},
        "clipped_4g_falls": evaluate_event_predictions(clip_fall_trials, fsm_cnn_065_preds, use_t_key="t_imp") if clip_fall_trials else {},
        "unclipped_falls": evaluate_event_predictions(noclip_fall_trials, fsm_cnn_065_preds, use_t_key="t_imp") if noclip_fall_trials else {},
    }

    # External Running FP/hour Test on ALL 15 verified Watch_clock Dataset V1 trials (zero leakage!)
    wc_segs = load_verified_segments(dataset_root, include_holdout=True)
    # Train final deployable FSM+CNN & soft-motion head on ALL 14 Young WEDA-FALL subjects (zero Watch_clock data!)
    all_yf, all_yf_y, all_ys, all_ys_y = [], [], [], []
    for tr in trials:
        if tr["group"] != "YOUNG":
            continue
        tc = trial_cache[tr["key"]]
        if len(tc["cand_X"]) > 0:
            all_yf.append(tc["cand_X"]); all_yf_y.append(tc["cand_y"])
        if tr["is_fall"] == 1 and tc["gt_win"] is not None:
            all_yf.append(tc["gt_win"][None, ...]); all_yf_y.append(np.asarray([1], dtype=np.int64))
        if len(tc["slide_X"]) > 0:
            all_ys.append(tc["slide_X"]); all_ys_y.append(tc["slide_y"])
    dep_fsm, mn_df, st_df = _train_fall_cnn(np.concatenate(all_yf), np.concatenate(all_yf_y), seed=seed, epochs=22)
    dep_sl, mn_ds, st_ds = _train_fall_cnn(np.concatenate(all_ys), np.concatenate(all_ys_y), seed=seed, epochs=15)

    # Fit deployable soft heads via 3-way OOF across all 14 Young subjects (never touches Watch_clock!)
    dep_oof_x, dep_oof_phys, dep_oof_y = [], [], []
    for grp in range(3):
        in_val = set(young_uids[grp::3])
        xi, yi = [], []
        for tr in trials:
            if tr["group"] != "YOUNG" or tr["user_id"] in in_val:
                continue
            tc = trial_cache[tr["key"]]
            if len(tc["cand_X"]) > 0:
                xi.append(tc["cand_X"]); yi.append(tc["cand_y"])
            if tr["is_fall"] == 1 and tc["gt_win"] is not None:
                xi.append(tc["gt_win"][None, ...]); yi.append(np.asarray([1], dtype=np.int64))
        m_in, mn_in, st_in = _train_fall_cnn(np.concatenate(xi, axis=0), np.concatenate(yi), seed=seed, epochs=18)
        for tr in trials:
            if tr["group"] != "YOUNG" or tr["user_id"] not in in_val:
                continue
            tc = trial_cache[tr["key"]]
            cands_tr = gate_preds[tr["key"]]
            if cands_tr:
                p_in = _predict_fall_cnn(m_in, mn_in, st_in, tc["cand_X"])
                dep_oof_x.append(_soft_features(cands_tr, p_in))
                dep_oof_phys.append(_physics_features(cands_tr, p_in))
                dep_oof_y.append(tc["cand_y"])
    y_dep_oof = np.concatenate(dep_oof_y)
    dep_soft = LogisticRegression(class_weight="balanced", max_iter=300, random_state=seed)
    dep_soft.fit(np.concatenate(dep_oof_x, axis=0), y_dep_oof)
    dep_phys = LogisticRegression(class_weight="balanced", max_iter=400, random_state=seed)
    dep_phys.fit(np.concatenate(dep_oof_phys, axis=0), y_dep_oof)

    ckpt_dir = Path(dataset_root) / "annotations" / "m14_artifacts"
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    torch.save(
        {
            "state_dict": dep_fsm.state_dict(),
            "mean": mn_df,
            "std": st_df,
            "in_channels": 4,
            "seq_len": 200,
            "soft_coef": dep_soft.coef_.tolist(),
            "soft_intercept": dep_soft.intercept_.tolist(),
            "phys_coef": dep_phys.coef_.tolist(),
            "phys_intercept": dep_phys.intercept_.tolist(),
        },
        ckpt_dir / "weda_fall_fsm_cnn.pt",
    )

    sos18 = butter(4, 18.0, btype="lowpass", fs=202.04, output="sos")
    zi18 = sosfilt_zi(sos18)
    freqs_audit = [5.0, 10.0, 12.0, 15.0, 18.0, 25.0, 35.0, 40.0, 50.0, 75.0, 100.0]
    _, h18 = sosfreqz(sos18, worN=freqs_audit, fs=202.04)
    lpf18_freq_db = {f"{int(f)}Hz": round(float(20.0 * np.log10(max(1e-8, abs(h)))), 2) for f, h in zip(freqs_audit, h18)}

    def _filt18_50hz(sig200: np.ndarray) -> np.ndarray:
        return np.stack(
            [sosfilt(sos18, sig200[:, c].astype(np.float64), zi=zi18 * float(sig200[0, c]))[0] for c in range(sig200.shape[1])],
            axis=1,
        )[::4].astype(np.float32)

    wc_ext: Dict[str, Any] = {}
    for variant, clip_g, use_lpf18 in (
        ("bmi260_raw_8g_acc_gyr_lpf18", None, True),
        ("bmi260_raw_8g_lpf42_legacy", None, False),
        ("fitbit_matched_4g_acc_gyr_lpf18", 4.0, True),
    ):
        tot_s = 0.0
        fp_dsp = fp_gate = fp_cnn = fp_fsm_raw = fp_fsm_055 = fp_fsm_065 = fp_fsm_soft = fp_fsm_phys = fp_fsm_phys_cd8 = 0
        for s in wc_segs:
            if use_lpf18:
                acc50 = _filt18_50hz(load_segment_signal_causal(dataset_root, s, 200.0, ACC_COLS))
                gyr50 = _filt18_50hz(load_segment_signal_causal(dataset_root, s, 200.0, GYR_COLS))
            else:
                acc50 = load_segment_signal_causal(dataset_root, s, 50.0, ACC_COLS)
                gyr50 = load_segment_signal_causal(dataset_root, s, 50.0, GYR_COLS)
            if clip_g is not None:
                acc50 = np.clip(acc50, -clip_g, clip_g)
            sig6 = np.concatenate([acc50, gyr50], axis=1)
            tg = np.arange(len(sig6), dtype=np.float64) * 0.02
            tot_s += float(tg[-1])
            ch4 = extract_invariant_4ch(sig6, fs=50.0)
            cands, d_alerts = run_fsm_stage1_and_dsp(tg, sig6, fs=50.0)
            fp_gate += len(cands)
            fp_dsp += len(d_alerts)
            if cands:
                X_c = np.stack([_slice_event_window_4ch(ch4, c["idx_imp"], 200, 75) for c in cands], axis=0)
                pr_c = _predict_fall_cnn(dep_fsm, mn_df, st_df, X_c)
                fp_fsm_raw += int(np.sum(pr_c >= 0.5))
                fp_fsm_055 += int(sum(1 for c, p in zip(cands, pr_c) if p >= 0.5 and c["post_std_g"] <= 0.55))
                fp_fsm_065 += int(sum(1 for c, p in zip(cands, pr_c) if p >= 0.5 and c["post_std_g"] <= 0.65))
                p_sf = dep_soft.predict_proba(_soft_features(cands, pr_c))[:, 1]
                fp_fsm_soft += int(np.sum(p_sf >= 0.5))
                p_ph = dep_phys.predict_proba(_physics_features(cands, pr_c))[:, 1]
                ph_alerts = [c for c, ps in zip(cands, p_ph) if ps >= 0.5]
                fp_fsm_phys += len(ph_alerts)
                fp_fsm_phys_cd8 += len(_dedup_event_alerts(ph_alerts, 8.0))
            sw_l, se_l = [], []
            for eidx in range(slide_win, len(ch4) + 1, slide_step):
                sw_l.append(ch4[eidx - slide_win : eidx]); se_l.append(eidx - 1)
            if sw_l:
                ps_wc = _predict_fall_cnn(dep_sl, mn_ds, st_ds, np.stack(sw_l, axis=0))
                fp_cnn += len(_cluster_cnn_sliding_events(tg, ps_wc, np.asarray(se_l), 0.5, 2.5))
        hrs = tot_s / 3600.0
        wc_ext[variant] = {
            "running_trials": len(wc_segs),
            "total_minutes": round(tot_s / 60.0, 2),
            "stage1_gate_triggers": int(fp_gate),
            "dsp_only_fp_per_hr": round(fp_dsp / hrs, 2),
            "cnn_only_fp_per_hr": round(fp_cnn / hrs, 2),
            "fsm_cnn_nogate_fp_per_hr": round(fp_fsm_raw / hrs, 2),
            "fsm_cnn_gate055_fp_per_hr": round(fp_fsm_055 / hrs, 2),
            "fsm_cnn_gate065_fp_per_hr": round(fp_fsm_065 / hrs, 2),
            "fsm_cnn_soft_motion_fp_per_hr": round(fp_fsm_soft / hrs, 2),
            "fsm_cnn_soft_physics_fp_per_hr": round(fp_fsm_phys / hrs, 2),
            "fsm_cnn_soft_physics_cd8s_fp_per_hr": round(fp_fsm_phys_cd8 / hrs, 2),
        }

    # Check impact of BMI260 +-1000 dps GYR clamp vs unclamped on WEDA-FALL deploy sensitivity/F1
    trials_unclamped = load_weda_fall_trials(weda_root, clip_gyr_dps=None)
    uncl_preds = {}
    for tr in trials_unclamped:
        ch4_u = extract_invariant_4ch(tr["sig6"], fs=50.0)
        cands_u, _ = run_fsm_stage1_and_dsp(tr["t_grid"], tr["sig6"], fs=50.0)
        if cands_u:
            Xc_u = np.stack([_slice_event_window_4ch(ch4_u, c["idx_imp"], 200, 75) for c in cands_u], axis=0)
            pr_u = _predict_fall_cnn(dep_fsm, mn_df, st_df, Xc_u)
            uncl_preds[tr["key"]] = [c for c, p in zip(cands_u, pr_u) if p >= 0.5 and c["post_std_g"] <= 0.65]
        else:
            uncl_preds[tr["key"]] = []
    gyr_uncl_eval = evaluate_event_predictions(trials_unclamped, uncl_preds)

    prune_pct = 100.0 * (1.0 - (total_gate_candidates / max(1, total_slide_windows)))
    out = {
        "dataset_audit": {
            "source": "WEDA-FALL (50 Hz), ODC-By v1.0",
            "n_trials": len(trials),
            "young_falls_simulated": 350,
            "young_adls": 462,
            "elder_adls": 157,
            "natural_falls": 0,
            "gap_gt_250ms_trials": len(gap_trials),
            "clipped_4g_fall_trials": len(clip_fall_trials),
            "fitbit_sense_acc_saturation_pm4g": True,
            "features_4ch": ["||a|| (g)", "||w||/250", "jerk(||a||)/20", "1-cos_tilt_causal"],
        },
        "model_size": {
            "arch": "TinyML1DCNN(in_channels=4, seq=200 @ 50Hz)",
            "params": count_model_params(dep_fsm),
            "int8_est_kb": round(count_model_params(dep_fsm) / 1024.0, 2),
            "macs_per_call": estimate_cnn_macs(4, 200, 2),
            "total_sliding_windows": int(total_slide_windows),
            "stage1_fsm_candidates": int(total_gate_candidates),
            "fsm_gate_prune_pct": round(prune_pct, 2),
        },
        "weda_fall_loso": {
            "STAGE1_IMPACT_GATE": res_stage1_gate,
            "DSP_ONLY_FSM": res_dsp_only,
            "CNN_ONLY_50HZ": res_cnn_only,
            "FSM_PLUS_CNN_NO_GATE": res_fsm_cnn,
            "FSM_PLUS_CNN_GATE_055G": res_fsm_055,
            "FSM_PLUS_CNN_GATE_065G": res_fsm_065,
            "FSM_PLUS_CNN_SOFT_MOTION": res_fsm_soft,
            "FSM_PLUS_CNN_SOFT_PHYSICS": res_fsm_phys,
        },
        "lpf18_freq_response_db": lpf18_freq_db,
        "event_dedup_audit": dedup_audit,
        "gap_clipping_and_gyro_audit": {
            **audit_slices,
            "deploy_model_unclamped_gyr_gate065": gyr_uncl_eval,
        },
        "external_watch_clock_running_non_fall": wc_ext,
    }
    if out_path is not None:
        out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


def _extract_wc_50hz_stream(
    dataset_root: Path,
    seg: Dict[str, Any],
    sos18: np.ndarray,
    zi18: np.ndarray,
    clip_g: Optional[float],
) -> Tuple[np.ndarray, np.ndarray, List[Dict[str, Any]], np.ndarray]:
    """Load Watch_clock 200Hz ACC+GYR, apply causal 18Hz LPF -> 50Hz, optional +-clip_g clamp."""
    acc200 = load_segment_signal_causal(dataset_root, seg, 200.0, ACC_COLS)
    gyr200 = load_segment_signal_causal(dataset_root, seg, 200.0, GYR_COLS)
    acc50 = np.stack(
        [sosfilt(sos18, acc200[:, c].astype(np.float64), zi=zi18 * float(acc200[0, c]))[0] for c in range(3)],
        axis=1,
    )[::4].astype(np.float32)
    gyr50 = np.stack(
        [sosfilt(sos18, gyr200[:, c].astype(np.float64), zi=zi18 * float(gyr200[0, c]))[0] for c in range(3)],
        axis=1,
    )[::4].astype(np.float32)
    if clip_g is not None:
        acc50 = np.clip(acc50, -float(clip_g), float(clip_g))
    sig6 = np.concatenate([acc50, gyr50], axis=1)
    tg = np.arange(len(sig6), dtype=np.float64) * 0.02
    ch4 = extract_invariant_4ch(sig6, fs=50.0)
    cands, _ = run_fsm_stage1_and_dsp(tg, sig6, fs=50.0)
    Xc = (
        np.stack([_slice_event_window_4ch(ch4, c["idx_imp"], 200, 75) for c in cands], axis=0)
        if cands
        else np.zeros((0, 200, 4), dtype=np.float32)
    )
    return tg, ch4, cands, Xc


def run_hnm_benchmark(
    weda_root: Path = Path("dataset/external/weda_fall"),
    dataset_root: Path = Path("dataset"),
    out_path: Optional[Path] = Path("dataset/annotations/weda_fall_hnm_results.json"),
    seed: int = 42,
) -> Dict[str, Any]:
    """Subject-disjoint Hard Negative Mining on Watch_clock running FPs with +-4g device-bias control."""
    torch.set_num_threads(4)
    trials = load_weda_fall_trials(weda_root, clip_gyr_dps=1000.0)
    young_uids = sorted({t["user_id"] for t in trials if t["group"] == "YOUNG"})
    elder_uids = sorted({t["user_id"] for t in trials if t["group"] == "ELDER"})
    elder_assign = {uid: young_uids[idx % len(young_uids)] for idx, uid in enumerate(elder_uids)}

    # Precompute WEDA Stage-1 candidates
    weda_cache: Dict[str, Dict[str, Any]] = {}
    for tr in trials:
        ch4 = extract_invariant_4ch(tr["sig6"], fs=50.0)
        cands, _ = run_fsm_stage1_and_dsp(tr["t_grid"], tr["sig6"], fs=50.0)
        cw, cy = [], []
        for c in cands:
            cw.append(_slice_event_window_4ch(ch4, c["idx_imp"], 200, 75))
            if tr["is_fall"] == 1:
                st, en = float(tr["fall_start_s"]), float(tr["fall_end_s"])
                cy.append(1 if (st - 0.5) <= c["t_imp"] <= (en + 1.0) else 0)
            else:
                cy.append(0)
        gt_win = None
        if tr["is_fall"] == 1:
            mid_t = 0.5 * (float(tr["fall_start_s"]) + float(tr["fall_end_s"]))
            mid_idx = int(np.argmin(np.abs(tr["t_grid"] - mid_t)))
            gt_win = _slice_event_window_4ch(ch4, mid_idx, 200, 75)
        weda_cache[tr["key"]] = {
            "cands": cands,
            "cand_X": np.stack(cw, axis=0) if cw else np.zeros((0, 200, 4), dtype=np.float32),
            "cand_y": np.asarray(cy, dtype=np.int64),
            "gt_win": gt_win,
        }

    # Precompute Watch_clock 15 trials in BOTH +-4g Fitbit-matched & +-8g BMI260-raw variants
    sos18 = butter(4, 18.0, btype="lowpass", fs=202.04, output="sos")
    zi18 = sosfilt_zi(sos18)
    wc_segs = load_verified_segments(dataset_root, include_holdout=True)
    holdout_trials = {"T051", "T056", "T062"}
    wc_subjs = ["P01", "P02", "P03"]
    wc_cache: Dict[str, Dict[str, Any]] = {}
    for s in wc_segs:
        tg4, _, cands4, X4 = _extract_wc_50hz_stream(dataset_root, s, sos18, zi18, clip_g=4.0)
        tg8, _, cands8, X8 = _extract_wc_50hz_stream(dataset_root, s, sos18, zi18, clip_g=None)
        wc_cache[s["trial"]] = {
            "seg": s,
            "dur_s": float(tg8[-1]),
            "is_holdout": s["trial"] in holdout_trials,
            "cands4": cands4,
            "X4": X4,
            "cands8": cands8,
            "X8": X8,
        }

    def _soft_feats(cands_list: List[Dict[str, Any]], probs: np.ndarray) -> np.ndarray:
        pr = np.clip(probs, 1e-4, 1.0 - 1e-4)
        logits = np.log(pr / (1.0 - pr))
        return np.stack(
            [
                logits,
                np.asarray([c["post_std_g"] for c in cands_list], dtype=np.float64),
                np.asarray([min(180.0, c["deg_change"]) / 90.0 for c in cands_list], dtype=np.float64),
            ],
            axis=1,
        )

    def _fit_soft_head(tr_list: List[Dict[str, Any]], extra_neg: List[Tuple[Dict[str, Any], np.ndarray]]) -> Tuple[nn.Module, np.ndarray, np.ndarray, LogisticRegression]:
        xw, yw = [], []
        for tr in tr_list:
            tc = weda_cache[tr["key"]]
            if len(tc["cand_X"]) > 0:
                xw.append(tc["cand_X"]); yw.append(tc["cand_y"])
            if tr["is_fall"] == 1 and tc["gt_win"] is not None:
                xw.append(tc["gt_win"][None, ...]); yw.append(np.asarray([1], dtype=np.int64))
        for _, hn_X in extra_neg:
            if len(hn_X) > 0:
                xw.append(hn_X); yw.append(np.zeros(len(hn_X), dtype=np.int64))
        mdl, mn, st = _train_fall_cnn(np.concatenate(xw), np.concatenate(yw), seed=seed, epochs=22)

        tr_uids = sorted({t["user_id"] for t in tr_list})
        oof_x, oof_y = [], []
        for grp in range(3):
            in_val = set(tr_uids[grp::3])
            xi, yi = [], []
            for tr in tr_list:
                if tr["user_id"] in in_val:
                    continue
                tc = weda_cache[tr["key"]]
                if len(tc["cand_X"]) > 0:
                    xi.append(tc["cand_X"]); yi.append(tc["cand_y"])
                if tr["is_fall"] == 1 and tc["gt_win"] is not None:
                    xi.append(tc["gt_win"][None, ...]); yi.append(np.asarray([1], dtype=np.int64))
            for _, hn_X in extra_neg:
                if len(hn_X) > 0:
                    xi.append(hn_X); yi.append(np.zeros(len(hn_X), dtype=np.int64))
            m_in, mn_in, st_in = _train_fall_cnn(np.concatenate(xi), np.concatenate(yi), seed=seed, epochs=18)
            for tr in tr_list:
                if tr["user_id"] not in in_val:
                    continue
                tc = weda_cache[tr["key"]]
                if tc["cands"]:
                    p_in = _predict_fall_cnn(m_in, mn_in, st_in, tc["cand_X"])
                    oof_x.append(_soft_feats(tc["cands"], p_in)); oof_y.append(tc["cand_y"])
        clf = LogisticRegression(class_weight="balanced", max_iter=300, random_state=seed)
        clf.fit(np.concatenate(oof_x), np.concatenate(oof_y))
        return mdl, mn, st, clf

    def _mine_hard_negatives(base_mdl: nn.Module, mn: np.ndarray, st: np.ndarray, allow_subj: str, use_raw8: bool) -> List[Tuple[Dict[str, Any], np.ndarray]]:
        """Mine ONLY false positives (p>=0.5) on TRAIN trials of the OTHER 2 Watch subjects (never test or holdout)."""
        mined = []
        for s in wc_segs:
            row = wc_cache[s["trial"]]
            if s["participant"] == allow_subj or row["is_holdout"]:
                continue
            cands = row["cands8"] if use_raw8 else row["cands4"]
            Xc = row["X8"] if use_raw8 else row["X4"]
            if len(Xc) > 0:
                pr = _predict_fall_cnn(base_mdl, mn, st, Xc)
                mask = pr >= 0.5
                if np.any(mask):
                    mined.append(([c for c, m in zip(cands, mask) if m], Xc[mask]))
        return mined

    # 1. Watch_clock strict 3-fold Leave-One-Subject-Out (unseen runner + unseen Holdout!)
    all_weda_young = [t for t in trials if t["group"] == "YOUNG"]
    base_mdl_w, base_mn_w, base_st_w, base_soft_w = _fit_soft_head(all_weda_young, [])
    wc_loso_counts: Dict[str, Dict[str, int]] = {
        k: {"fp": 0, "cands": 0}
        for k in (
            "BASE_GATE_055G", "BASE_GATE_065G", "BASE_SOFT_MOTION", "BASE_NOGATE",
            "HNM_4G_NOGATE", "HNM_4G_GATE_065G", "HNM_4G_SOFT_MOTION", "HNM_4G_SOFT_CD8S",
            "HNM_8G_NOGATE_BIAS_CHECK",
        )
    }
    wc_tot_s = 0.0
    for te_subj in wc_subjs:
        hn4 = _mine_hard_negatives(base_mdl_w, base_mn_w, base_st_w, te_subj, use_raw8=False)
        hn8 = _mine_hard_negatives(base_mdl_w, base_mn_w, base_st_w, te_subj, use_raw8=True)
        h4_mdl, h4_mn, h4_st, h4_soft = _fit_soft_head(all_weda_young, hn4)
        h8_mdl, h8_mn, h8_st, _ = _fit_soft_head(all_weda_young, hn8)

        # Also test HNM-4G on BOTH 4g-matched unseen test AND raw +-8g unseen BMI260 test!
        for s in wc_segs:
            if s["participant"] != te_subj:
                continue
            row = wc_cache[s["trial"]]
            wc_tot_s += row["dur_s"]
            c8, X8 = row["cands8"], row["X8"]
            if len(X8) == 0:
                continue
            p_base = _predict_fall_cnn(base_mdl_w, base_mn_w, base_st_w, X8)
            p_bs = base_soft_w.predict_proba(_soft_feats(c8, p_base))[:, 1]
            p_h4 = _predict_fall_cnn(h4_mdl, h4_mn, h4_st, X8)
            p_h4s = h4_soft.predict_proba(_soft_feats(c8, p_h4))[:, 1]
            p_h8 = _predict_fall_cnn(h8_mdl, h8_mn, h8_st, X8)

            wc_loso_counts["BASE_NOGATE"]["fp"] += int(np.sum(p_base >= 0.5))
            wc_loso_counts["BASE_GATE_055G"]["fp"] += int(sum(1 for c, p in zip(c8, p_base) if p >= 0.5 and c["post_std_g"] <= 0.55))
            wc_loso_counts["BASE_GATE_065G"]["fp"] += int(sum(1 for c, p in zip(c8, p_base) if p >= 0.5 and c["post_std_g"] <= 0.65))
            wc_loso_counts["BASE_SOFT_MOTION"]["fp"] += int(np.sum(p_bs >= 0.5))
            wc_loso_counts["HNM_4G_NOGATE"]["fp"] += int(np.sum(p_h4 >= 0.5))
            wc_loso_counts["HNM_4G_GATE_065G"]["fp"] += int(sum(1 for c, p in zip(c8, p_h4) if p >= 0.5 and c["post_std_g"] <= 0.65))
            wc_loso_counts["HNM_4G_SOFT_MOTION"]["fp"] += int(np.sum(p_h4s >= 0.5))
            h4s_alerts = [c for c, p in zip(c8, p_h4s) if p >= 0.5]
            wc_loso_counts["HNM_4G_SOFT_CD8S"]["fp"] += len(_dedup_event_alerts(h4s_alerts, 8.0))
            wc_loso_counts["HNM_8G_NOGATE_BIAS_CHECK"]["fp"] += int(np.sum(p_h8 >= 0.5))
            print(f"  [HNM WC_LOSO] test={te_subj} {s['trial']} base_soft={int(np.sum(p_bs>=0.5))} h4_soft={len(h4s_alerts)} h4_cd8={len(_dedup_event_alerts(h4s_alerts,8.0))}", flush=True)

    wc_hrs = wc_tot_s / 3600.0
    wc_loso_summary = {
        k: {"fp_count": v["fp"], "fp_per_hour": round(v["fp"] / wc_hrs, 2)}
        for k, v in wc_loso_counts.items()
    }

    # 2. Strict WEDA-FALL 14-fold LOSO with coupled Watch_clock HNM (neither WEDA test user nor WC test user seen!)
    hnm4_preds: Dict[str, List[Dict[str, Any]]] = {}
    hnm4_055_preds: Dict[str, List[Dict[str, Any]]] = {}
    hnm4_065_preds: Dict[str, List[Dict[str, Any]]] = {}
    hnm4_soft_preds: Dict[str, List[Dict[str, Any]]] = {}
    hnm4_soft_cd8_preds: Dict[str, List[Dict[str, Any]]] = {}
    hnm8_preds: Dict[str, List[Dict[str, Any]]] = {}

    for fold_idx, te_uid in enumerate(young_uids):
        te_wc = wc_subjs[fold_idx % len(wc_subjs)]
        te_elder_set = {eu for eu, mapped in elder_assign.items() if mapped == te_uid}
        tr_weda = [t for t in trials if t["group"] == "YOUNG" and t["user_id"] != te_uid]
        te_weda = [t for t in trials if (t["user_id"] == te_uid or t["user_id"] in te_elder_set)]

        # First train fold base CNN on WEDA train only, then mine ONLY from Watch_clock != te_wc (and != holdout)
        x_b, y_b = [], []
        for tr in tr_weda:
            tc = weda_cache[tr["key"]]
            if len(tc["cand_X"]) > 0:
                x_b.append(tc["cand_X"]); y_b.append(tc["cand_y"])
            if tr["is_fall"] == 1 and tc["gt_win"] is not None:
                x_b.append(tc["gt_win"][None, ...]); y_b.append(np.asarray([1], dtype=np.int64))
        fb_mdl, fb_mn, fb_st = _train_fall_cnn(np.concatenate(x_b), np.concatenate(y_b), seed=seed, epochs=22)

        hn4_f = _mine_hard_negatives(fb_mdl, fb_mn, fb_st, te_wc, use_raw8=False)
        hn8_f = _mine_hard_negatives(fb_mdl, fb_mn, fb_st, te_wc, use_raw8=True)
        m4, mn4, st4, s4 = _fit_soft_head(tr_weda, hn4_f)
        m8, mn8, st8, _ = _fit_soft_head(tr_weda, hn8_f)
        print(f"  [HNM WEDA_LOSO] U{te_uid:02d} (wc_held={te_wc}, hn4={sum(len(x) for _,x in hn4_f)}, hn8={sum(len(x) for _,x in hn8_f)})", flush=True)

        for tr in te_weda:
            k = tr["key"]
            tc = weda_cache[k]
            if len(tc["cand_X"]) > 0:
                cands_k = tc["cands"]
                p4 = _predict_fall_cnn(m4, mn4, st4, tc["cand_X"])
                p4s = s4.predict_proba(_soft_feats(cands_k, p4))[:, 1]
                p8 = _predict_fall_cnn(m8, mn8, st8, tc["cand_X"])
                hnm4_preds[k] = [c for c, pr in zip(cands_k, p4) if pr >= 0.5]
                hnm4_055_preds[k] = [c for c, pr in zip(cands_k, p4) if pr >= 0.5 and c["post_std_g"] <= 0.55]
                hnm4_065_preds[k] = [c for c, pr in zip(cands_k, p4) if pr >= 0.5 and c["post_std_g"] <= 0.65]
                s_alerts = [c for c, ps in zip(cands_k, p4s) if ps >= 0.5]
                hnm4_soft_preds[k] = s_alerts
                hnm4_soft_cd8_preds[k] = _dedup_event_alerts(s_alerts, 8.0)
                hnm8_preds[k] = [c for c, pr in zip(cands_k, p8) if pr >= 0.5]
            else:
                hnm4_preds[k] = hnm4_055_preds[k] = hnm4_065_preds[k] = hnm4_soft_preds[k] = hnm4_soft_cd8_preds[k] = hnm8_preds[k] = []

    res_hnm = {
        "protocol": "Subject-disjoint 3-fold Watch_clock LOSO (Train-only HNM excluding test subject & Holdout T051/T056/T062) + coupled 14-fold WEDA-FALL LOSO",
        "watch_clock_unseen_minutes": round(wc_tot_s / 60.0, 2),
        "watch_clock_unseen_running_fp_hr": wc_loso_summary,
        "weda_fall_loso_after_hnm": {
            "HNM_4G_NOGATE": evaluate_event_predictions(trials, hnm4_preds),
            "HNM_4G_GATE_055G": evaluate_event_predictions(trials, hnm4_055_preds),
            "HNM_4G_GATE_065G": evaluate_event_predictions(trials, hnm4_065_preds),
            "HNM_4G_SOFT_MOTION": evaluate_event_predictions(trials, hnm4_soft_preds),
            "HNM_4G_SOFT_CD8S": evaluate_event_predictions(trials, hnm4_soft_cd8_preds),
            "HNM_8G_NOGATE_BIAS_CHECK": evaluate_event_predictions(trials, hnm8_preds),
        },
    }
    if out_path is not None:
        out_path.write_text(json.dumps(res_hnm, indent=2), encoding="utf-8")
    return res_hnm


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="WEDA-FALL Audit & 50Hz Fall Detection Baselines")
    p.add_argument("--weda-root", type=Path, default=Path("dataset/external/weda_fall"))
    p.add_argument("--dataset-root", type=Path, default=Path("dataset"))
    p.add_argument("--out", type=Path, default=Path("dataset/annotations/weda_fall_results.json"))
    p.add_argument("--mode", choices=["base", "hnm"], default="base")
    args = p.parse_args()
    if args.mode == "hnm":
        out_hnm = Path("dataset/annotations/weda_fall_hnm_results.json") if args.out.name == "weda_fall_results.json" else args.out
        res = run_hnm_benchmark(args.weda_root, args.dataset_root, out_hnm)
    else:
        res = run_weda_fall_benchmark(args.weda_root, args.dataset_root, args.out)
    print(json.dumps(res, indent=2))
