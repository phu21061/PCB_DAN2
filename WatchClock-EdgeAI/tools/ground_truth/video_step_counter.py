"""Independent OpenCV foot-ROI step counter and standardized 60s step evaluation window."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from scipy.signal import butter, find_peaks, sosfiltfilt

from .video_pts import VideoMetadata, read_video_metadata


@dataclass
class StepEvalWindow:
    imu_start_s: float
    imu_end_s: float
    video_start_s: float
    video_end_s: float
    duration_s: float
    clipped_by_duration: bool
    note: str


def propose_step_eval_window(
    imu_steady_start_s: float,
    imu_steady_end_s: float,
    offset_s: float,
    drift_s_per_s: float,
    imu_duration_s: float,
    video_duration_s: float,
    excluded_clip_ranges_s: Optional[List[List[float]]] = None,
    target_duration_s: float = 60.0,
    sync_buffer_s: float = 1.5,
) -> StepEvalWindow:
    """
    Select a standardized clean 60s steady-running sub-interval strictly inside
    the Video <-> IMU valid overlap (excluding sync edge buffer and clipping clusters).
    Falls back to maximum clean overlap if < 60s.
    """
    scale = max(0.5, 1.0 + float(drift_s_per_s))
    cov_imu_min = max(0.0, float(offset_s) + sync_buffer_s)
    cov_imu_max = min(float(imu_duration_s), float(offset_s) + float(video_duration_s) * scale - sync_buffer_s)

    safe_s = max(float(imu_steady_start_s) + sync_buffer_s, cov_imu_min)
    safe_e = min(float(imu_steady_end_s) - sync_buffer_s, cov_imu_max)

    # Keep clear of any IMU clipping cluster (+1.5s margin)
    for pair in (excluded_clip_ranges_s or []):
        cs, ce = float(pair[0]) - 1.5, float(pair[1]) + 1.5
        if cs <= safe_s <= ce:
            safe_s = max(safe_s, ce)
        elif cs <= safe_e <= ce:
            safe_e = min(safe_e, cs)

    if safe_e <= safe_s:
        safe_s = cov_imu_min
        safe_e = max(cov_imu_min + 1.0, cov_imu_max)

    avail = safe_e - safe_s
    if avail >= target_duration_s:
        # Center the 60s evaluation window inside the steady plateau
        margin = 0.5 * (avail - target_duration_s)
        imu_s = safe_s + margin
        imu_e = imu_s + target_duration_s
        clipped = False
        note = f"Doan 60.0s chuan trong vung giao on dinh (bo dem bien +-{sync_buffer_s}s)"
    else:
        imu_s = safe_s
        imu_e = safe_e
        clipped = True
        note = f"Doan sach giao nhau {avail:.2f}s (< 60s); giu nguyen thoi luong thuc te"

    vid_s = max(0.0, (imu_s - float(offset_s)) / scale)
    vid_e = min(float(video_duration_s), (imu_e - float(offset_s)) / scale)
    return StepEvalWindow(
        imu_start_s=round(imu_s, 3),
        imu_end_s=round(imu_e, 3),
        video_start_s=round(vid_s, 3),
        video_end_s=round(vid_e, 3),
        duration_s=round(vid_e - vid_s, 3),
        clipped_by_duration=clipped,
        note=note,
    )


def _auto_detect_foot_roi(frames_arr: np.ndarray) -> Tuple[float, float, float, float]:
    """Locate moving bright-shoe ROI (normalized y0, y1, x0, x1) from initial frames without IMU."""
    n = min(len(frames_arr), 90)
    sub = frames_arr[:n]
    mot = np.mean(np.abs(np.diff(sub, axis=0)), axis=0)
    rng = np.percentile(sub, 92, axis=0) - np.percentile(sub, 10, axis=0)
    score = rng * (mot > np.percentile(mot, 70))

    h, w = frames_arr.shape[1], frames_arr.shape[2]
    yc = int(np.argmax(np.mean(score, axis=1)))
    xc = int(np.argmax(np.mean(score, axis=0)))

    y0 = max(0.0, (yc - 0.14 * h) / h)
    y1 = min(1.0, (yc + 0.10 * h) / h)
    x0 = max(0.0, (xc - 0.28 * w) / w)
    x1 = min(1.0, (xc + 0.28 * w) / w)
    return (round(y0, 3), round(y1, 3), round(x0, 3), round(x1, 3))


def detect_steps_from_video(
    video_path: Path,
    vmeta: VideoMetadata,
    video_start_s: float,
    video_end_s: float,
    offset_s: float = 0.0,
    drift_s_per_s: float = 0.0,
    roi_norm: Optional[Tuple[float, float, float, float]] = None,
    target_fps: float = 30.0,
) -> Dict[str, Any]:
    """
    Independent OpenCV foot-ROI step detector.
    Does NOT use IMU cadence, IMU step count, or doubling of single-foot peaks.
    Bandpass-isolates the bilateral step harmonic [2.0, 4.2] Hz in the moving shoe ROI.
    """
    f0 = vmeta.nearest_frame(video_start_s)
    f1 = vmeta.nearest_frame(video_end_s)
    if f1 <= f0 + 10:
        return {
            "step_count_video": 0,
            "step_times_video_s": [],
            "step_times_imu_s": [],
            "cadence_video_spm": 0.0,
            "f_step_hz": 0.0,
            "confidence": "LOW",
            "snr": 0.0,
            "roi_norm": list(roi_norm) if roi_norm else [0.5, 0.9, 0.1, 0.9],
            "duration_s": 0.0,
            "method": "OPENCV_FOOT_ROI_BILATERAL",
        }

    stride = max(1, int(round(vmeta.fps_mean / target_fps)))
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError(f"Cannot open video: {video_path}")
    cap.set(cv2.CAP_PROP_ORIENTATION_AUTO, 1.0)
    cap.set(cv2.CAP_PROP_POS_FRAMES, float(f0))

    frames: List[np.ndarray] = []
    pts_list: List[float] = []
    for rel_i in range(0, f1 - f0 + 1):
        ok = cap.grab()
        if not ok:
            break
        if rel_i % stride == 0:
            ok2, fr = cap.retrieve()
            if ok2 and fr is not None:
                small_w = 160
                small_h = max(64, int(round(small_w * fr.shape[0] / fr.shape[1])))
                sm = cv2.resize(fr, (small_w, small_h), interpolation=cv2.INTER_AREA)
                frames.append(cv2.cvtColor(sm, cv2.COLOR_BGR2GRAY).astype(np.float32))
                pts_list.append(vmeta.pts_at(f0 + rel_i))
    cap.release()

    if len(frames) < 20:
        return {
            "step_count_video": 0,
            "step_times_video_s": [],
            "step_times_imu_s": [],
            "cadence_video_spm": 0.0,
            "f_step_hz": 0.0,
            "confidence": "LOW",
            "snr": 0.0,
            "roi_norm": list(roi_norm) if roi_norm else [0.5, 0.9, 0.1, 0.9],
            "duration_s": 0.0,
            "method": "OPENCV_FOOT_ROI_BILATERAL",
        }

    arr = np.stack(frames, axis=0)
    ts = np.asarray(pts_list, dtype=np.float64)
    dt_med = float(np.median(np.diff(ts)))
    fs = 1.0 / max(1e-4, dt_med)
    dur_s = float(ts[-1] - ts[0])

    if roi_norm is None:
        roi_norm = _auto_detect_foot_roi(arr)

    h, w = arr.shape[1], arr.shape[2]
    ry0 = max(0, min(h - 4, int(round(roi_norm[0] * h))))
    ry1 = max(ry0 + 4, min(h, int(round(roi_norm[1] * h))))
    rx0 = max(0, min(w - 4, int(round(roi_norm[2] * w))))
    rx1 = max(rx0 + 4, min(w, int(round(roi_norm[3] * w))))
    roi = arr[:, ry0:ry1, rx0:rx1]

    # Combine frame-difference motion & lower-belt bright shoe foreground cleanly
    fdiff = np.mean(np.abs(np.diff(roi, axis=0, prepend=roi[:1])), axis=(1, 2))
    bg = np.percentile(roi, 20, axis=0)
    fg = np.maximum(0.0, roi - bg)
    # Weight pixels dynamically active rather than static background highlights
    fg_mean = np.mean(fg, axis=(1, 2))

    # Normalize & score spectral peak in bilateral step band [2.0, 4.2] Hz independently from video
    best_sig = None
    best_snr = -1.0
    best_f_step = 2.8
    best_name = "fdiff"
    for cname, raw_sig in (("fdiff", fdiff), ("fg_mean", fg_mean)):
        s = raw_sig - np.mean(raw_sig)
        if np.std(s) < 1e-5:
            continue
        s_norm = s / np.std(s)
        freqs = np.fft.rfftfreq(len(s_norm), d=1.0 / fs)
        spec = np.abs(np.fft.rfft(s_norm))
        band = (freqs >= 2.0) & (freqs <= 4.2)
        if not np.any(band):
            continue
        b_spec = spec[band]
        b_freqs = freqs[band]
        pk_idx = int(np.argmax(b_spec))
        med_noise = float(np.median(b_spec)) + 1e-6
        snr = float(b_spec[pk_idx] / med_noise)
        if snr > best_snr:
            best_snr = snr
            best_f_step = float(b_freqs[pk_idx])
            best_sig = s_norm
            best_name = cname

    if best_sig is None:
        return {
            "step_count_video": 0,
            "step_times_video_s": [],
            "step_times_imu_s": [],
            "cadence_video_spm": 0.0,
            "f_step_hz": 0.0,
            "confidence": "LOW",
            "snr": 0.0,
            "roi_norm": list(roi_norm),
            "duration_s": round(dur_s, 3),
            "method": "OPENCV_FOOT_ROI_BILATERAL",
        }

    # Narrow adaptive bandpass around video-only f_step (+-0.8 Hz clamped to [1.85, 4.5] Hz)
    lo_hz = max(1.85, best_f_step - 0.75)
    hi_hz = min(min(4.6, 0.45 * fs), best_f_step + 0.85)
    sos = butter(3, [lo_hz, hi_hz], btype="bandpass", fs=fs, output="sos")
    filt = sosfiltfilt(sos, best_sig)

    # Minimum inter-step spacing from video f_step (prevents double-counting within 1 landing)
    min_dist_samples = max(4, int(round(0.62 * fs / max(best_f_step, 1.8))))
    prom = max(0.25, 0.35 * float(np.std(filt)))
    pks, _ = find_peaks(filt, distance=min_dist_samples, prominence=prom)

    step_vid_ts = [round(float(ts[int(p)]), 3) for p in pks]
    scale = max(0.5, 1.0 + float(drift_s_per_s))
    step_imu_ts = [round(float(tv) * scale + float(offset_s), 3) for tv in step_vid_ts]

    cadence_spm = (len(step_vid_ts) / max(0.5, dur_s)) * 60.0 if dur_s > 0 else 0.0
    conf = "HIGH" if best_snr >= 4.0 else ("MED" if best_snr >= 2.5 else "LOW")

    return {
        "step_count_video": int(len(step_vid_ts)),
        "step_times_video_s": step_vid_ts,
        "step_times_imu_s": step_imu_ts,
        "cadence_video_spm": round(cadence_spm, 1),
        "f_step_hz": round(best_f_step, 3),
        "confidence": conf,
        "snr": round(best_snr, 2),
        "signal_used": best_name,
        "roi_norm": [float(x) for x in roi_norm],
        "video_start_s": round(float(video_start_s), 3),
        "video_end_s": round(float(video_end_s), 3),
        "duration_s": round(dur_s, 3),
        "method": "OPENCV_FOOT_ROI_BILATERAL",
    }
