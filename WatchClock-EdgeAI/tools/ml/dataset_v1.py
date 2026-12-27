"""Dataset V1 loader, timestamp-aware anti-aliased resampling, and strict LOSO splitter."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from scipy.signal import butter, sosfiltfilt

ACC_COLS = ("ax", "ay", "az")
GYR_COLS = ("gx", "gy", "gz")
ALL_6_COLS = ACC_COLS + GYR_COLS

# Fixed LOSO folds matching project protocol
LOSO_FOLDS: List[Tuple[str, List[str], str]] = [
    ("Fold 1", ["P02", "P03"], "P01"),
    ("Fold 2", ["P01", "P03"], "P02"),
    ("Fold 3", ["P01", "P02"], "P03"),
]

VALID_BINARY_LABELS = {"HEEL": 0, "FOREFOOT": 1}


def load_verified_segments(
    dataset_root: Path,
    include_holdout: bool = False,
    allowed_sources: Tuple[str, ...] = ("VIDEO_VERIFIED", "PARTIAL_VIDEO_VERIFIED", "VIDEO_AI_REVIEWED"),
) -> List[Dict[str, Any]]:
    """
    Load clean binary Foot Strike segments from ground_truth_annotations.csv.
    Excludes DRAFT, REVIEW_REQUIRED, UNCERTAIN, MIDFOOT, TRANSITION, INVALID, clipping segments,
    and keeps NATURAL_HOLDOUT_EVAL segregated unless explicitly requested.
    """
    ann_path = Path(dataset_root) / "annotations" / "ground_truth_annotations.csv"
    if not ann_path.exists():
        raise FileNotFoundError(f"Missing {ann_path}")

    segments: List[Dict[str, Any]] = []
    with ann_path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            role = (row.get("dataset_split_role") or "").strip()
            if role == "EXCLUDE_DRAFT" or role == "REVIEW_REQUIRED":
                continue
            if role == "NATURAL_HOLDOUT_EVAL" and not include_holdout:
                continue
            if str(row.get("usable_foot_strike", "")).lower() != "true":
                continue
            v_lbl = (row.get("verified_label") or "").strip().upper()
            v_meth = (row.get("verification_method") or "").strip().upper()
            if v_lbl not in VALID_BINARY_LABELS:
                continue
            if v_meth not in allowed_sources:
                continue
            if int(row.get("clipping_acc_samples") or 0) > 0 or int(row.get("clipping_gyr_samples") or 0) > 0:
                continue

            segments.append({
                "trial": row["trial"].strip(),
                "participant": row["participant"].strip(),
                "stem": row["stem"].strip(),
                "imu_start_s": float(row["imu_start_s"]),
                "imu_end_s": float(row["imu_end_s"]),
                "label_str": v_lbl,
                "label": VALID_BINARY_LABELS[v_lbl],
                "verification_method": v_meth,
                "dataset_split_role": role,
                "speed_kmh": float(row["speed_kmh"]) if row.get("speed_kmh") else None,
            })
    return segments


def load_segment_signal_resampled(
    dataset_root: Path,
    seg: Dict[str, Any],
    target_hz: float = 200.0,
    channels: Tuple[str, ...] = ALL_6_COLS,
) -> np.ndarray:
    """
    Load RAW BMI260 CSV for a verified segment using actual Sensor Time timestamps,
    convert to physical units (g / dps) without modifying RAW files, and resample to
    uniform target_hz with zero-phase Butterworth anti-aliasing filtering when downsampling.
    Returns float32 array of shape (N, len(channels)).
    """
    collected = Path(dataset_root) / "collected"
    stem = seg["stem"]
    pid = seg["participant"]
    meta_p = collected / pid / stem / f"{stem}_meta.json"
    csv_p = collected / pid / stem / f"{stem}.csv"
    if not csv_p.exists() or not meta_p.exists():
        raise FileNotFoundError(f"Missing RAW files for {stem}")

    meta = json.loads(meta_p.read_text(encoding="utf-8"))
    acc_lsb = float(meta.get("accel_lsb_per_g") or meta.get("mcu_session_meta", {}).get("accel_lsb_per_g") or 4096)
    gyr_lsb_1000 = float(
        meta.get("gyro_lsb_per_1000dps")
        or meta.get("mcu_session_meta", {}).get("gyro_lsb_per_1000dps")
        or 32768
    )
    gyr_scale = gyr_lsb_1000 / 1000.0

    sidx_l: List[int] = []
    ts_l: List[int] = []
    tsv_l: List[int] = []
    ch_lists: Dict[str, List[int]] = {c: [] for c in channels}

    with csv_p.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            sidx_l.append(int(row["sample_index"]))
            ts_l.append(int(row["timestamp_us"]))
            tsv_l.append(int(row["timestamp_valid"]))
            for c in channels:
                ch_lists[c].append(int(row[c]))

    sidx = np.asarray(sidx_l, dtype=np.int64)
    ts_us = np.asarray(ts_l, dtype=np.int64)
    tsv = np.asarray(tsv_l, dtype=np.uint8)

    valid_idx = np.flatnonzero(tsv == 1)
    i0, i1 = int(valid_idx[0]), int(valid_idx[-1])
    odr_meas = float(sidx[i1] - sidx[i0]) / (float(ts_us[i1] - ts_us[i0]) * 1e-6)
    t_anchor = float(ts_us[i0]) * 1e-6 - float(sidx[i0] - sidx[0]) / odr_meas
    t_s = np.array(
        [
            (float(ts_us[k]) * 1e-6 - t_anchor) if tsv[k] == 1 else (float(sidx[k] - sidx[0]) / odr_meas)
            for k in range(len(sidx))
        ],
        dtype=np.float64,
    )
    t_s = np.maximum.accumulate(np.maximum(0.0, t_s))

    # Extract segment with tiny boundary pad before filtering, then slice strictly inside [imu_start_s, imu_end_s]
    pad_s = 0.25
    m_pad = (t_s >= max(0.0, seg["imu_start_s"] - pad_s)) & (t_s <= min(float(t_s[-1]), seg["imu_end_s"] + pad_s))
    t_sub = t_s[m_pad]

    cols_phys = []
    for c in channels:
        raw_arr = np.asarray(ch_lists[c], dtype=np.float64)[m_pad]
        phys = raw_arr / (acc_lsb if c.startswith("a") else gyr_scale)
        cols_phys.append(phys)
    data = np.stack(cols_phys, axis=1)  # (M, C)

    # Anti-aliasing filter before resampling if target_hz < 0.9 * odr_meas (e.g., 200 -> 100 Hz)
    if target_hz < 0.9 * odr_meas and len(data) > 24:
        cutoff_hz = 0.42 * float(target_hz)
        sos = butter(4, cutoff_hz, btype="lowpass", fs=odr_meas, output="sos")
        data = sosfiltfilt(sos, data, axis=0)

    # Resample cleanly onto exact uniform grid strictly within [imu_start_s, imu_end_s]
    dt = 1.0 / float(target_hz)
    t_grid = np.arange(seg["imu_start_s"], seg["imu_end_s"] - 1e-6, dt, dtype=np.float64)
    out = np.empty((len(t_grid), len(channels)), dtype=np.float32)
    for c_i in range(len(channels)):
        out[:, c_i] = np.interp(t_grid, t_sub, data[:, c_i]).astype(np.float32)
    return out


def slice_windows(
    signal: np.ndarray,
    label: int,
    window_s: float,
    hz: float,
    overlap: float = 0.5,
) -> Tuple[np.ndarray, np.ndarray]:
    """Slice one contiguous verified segment into non-leaking sliding windows."""
    win_len = int(round(window_s * hz))
    step = max(1, int(round(win_len * (1.0 - overlap))))
    if len(signal) < win_len:
        return np.empty((0, win_len, signal.shape[1]), dtype=np.float32), np.empty((0,), dtype=np.int64)
    wins = [signal[start:start + win_len] for start in range(0, len(signal) - win_len + 1, step)]
    X = np.stack(wins, axis=0).astype(np.float32)
    y = np.full((len(wins),), int(label), dtype=np.int64)
    return X, y


def build_loso_fold_windows(
    dataset_root: Path,
    segments: List[Dict[str, Any]],
    train_subjects: List[str],
    test_subject: str,
    target_hz: float,
    window_s: float,
    channels: Tuple[str, ...],
    overlap: float = 0.5,
    signal_cache: Optional[Dict[Tuple[str, float, Tuple[str, ...]], np.ndarray]] = None,
) -> Dict[str, Any]:
    """
    Split by subject BEFORE windowing, then normalize channels using Train mean/std only.
    Returns X_train, y_train, X_test, y_test, train_meta, test_meta, scaler_mean, scaler_std.
    """
    assert test_subject not in train_subjects, "Subject leakage detected!"

    X_tr_list, y_tr_list, tr_meta = [], [], []
    X_te_list, y_te_list, te_meta = [], [], []

    for seg in segments:
        pid = seg["participant"]
        if pid not in train_subjects and pid != test_subject:
            continue
        cache_key = (seg["trial"], float(target_hz), tuple(channels))
        if signal_cache is not None and cache_key in signal_cache:
            sig = signal_cache[cache_key]
        else:
            sig = load_segment_signal_resampled(dataset_root, seg, target_hz=target_hz, channels=channels)
            if signal_cache is not None:
                signal_cache[cache_key] = sig
        Xw, yw = slice_windows(sig, seg["label"], window_s=window_s, hz=target_hz, overlap=overlap)
        if len(Xw) == 0:
            continue
        meta_row = (seg["trial"], pid, seg["label_str"], seg.get("speed_kmh"))
        if pid in train_subjects:
            X_tr_list.append(Xw)
            y_tr_list.append(yw)
            tr_meta.extend([meta_row] * len(Xw))
        else:
            X_te_list.append(Xw)
            y_te_list.append(yw)
            te_meta.extend([meta_row] * len(Xw))

    X_train = np.concatenate(X_tr_list, axis=0)
    y_train = np.concatenate(y_tr_list, axis=0)
    X_test = np.concatenate(X_te_list, axis=0)
    y_test = np.concatenate(y_te_list, axis=0)

    # Fit Z-score scaler ONLY on Train windows (zero data leakage)
    mean = X_train.mean(axis=(0, 1), keepdims=True)
    std = np.maximum(1e-6, X_train.std(axis=(0, 1), keepdims=True))
    X_train_norm = ((X_train - mean) / std).astype(np.float32)
    X_test_norm = ((X_test - mean) / std).astype(np.float32)

    return {
        "X_train_raw": X_train,
        "X_test_raw": X_test,
        "X_train": X_train_norm,
        "y_train": y_train,
        "X_test": X_test_norm,
        "y_test": y_test,
        "train_meta": tr_meta,
        "test_meta": te_meta,
        "scaler_mean": mean.squeeze().tolist(),
        "scaler_std": std.squeeze().tolist(),
    }
