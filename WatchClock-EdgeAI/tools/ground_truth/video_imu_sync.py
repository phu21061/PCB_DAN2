"""M08.2 Video-IMU segment synchronization, steady-state segmentation, and step-counter assist."""

from __future__ import annotations

import csv
from dataclasses import dataclass, asdict
from datetime import datetime
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from scipy.signal import butter, find_peaks, sosfiltfilt

from .video_pts import VideoMetadata, read_video_metadata


@dataclass
class ImuSessionData:
    trial_id: str
    stem: str
    participant_id: str
    csv_path: str
    meta_path: str
    meta: Dict[str, Any]
    t_s: np.ndarray            # float64 relative seconds from sample 0
    sample_index: np.ndarray   # int64
    timestamp_valid: np.ndarray  # uint8
    ax_g: np.ndarray
    ay_g: np.ndarray
    az_g: np.ndarray
    acc_mag_g: np.ndarray
    gx_dps: np.ndarray
    gy_dps: np.ndarray
    gz_dps: np.ndarray
    gyr_mag_dps: np.ndarray
    acc_clip_mask: np.ndarray  # bool
    gyr_clip_mask: np.ndarray  # bool
    odr_hz: float
    duration_s: float
    acc_clip_events: List[Dict[str, Any]]
    gyr_clip_events: List[Dict[str, Any]]


@dataclass
class SyncProposal:
    trial_id: str
    imu_start_s: float
    imu_end_s: float
    video_start_s: float
    video_end_s: float
    offset_s: float             # t_imu_s ~= t_video_s + offset_s (i.e., IMU_t0 to video_t0 shift)
    drift_s_per_s: float        # linear scale (0.0 when dual anchor unreliable)
    sync_confidence: str        # SEGMENT_HIGH | SEGMENT_MED | WALL_CLOCK_ONLY | NO_VIDEO
    sync_method: str
    imu_active_start_s: float
    imu_active_end_s: float
    video_gait_onset_s: Optional[float]
    video_gait_offset_s: Optional[float]
    excluded_clip_ranges_s: List[List[float]]
    rep_clips_pct: List[Dict[str, Any]]
    cadence_hz: float
    estimated_steps_steady: int
    estimated_steps_active: int
    estimated_steps_full: int
    notes: str


def _group_mask_intervals(t_s: np.ndarray, mask: np.ndarray) -> List[Dict[str, Any]]:
    idx = np.flatnonzero(mask)
    if len(idx) == 0:
        return []
    events: List[Dict[str, Any]] = []
    start = idx[0]
    prev = idx[0]
    for cur in idx[1:]:
        if cur - prev <= 3:
            prev = cur
        else:
            events.append({
                "start_s": round(float(t_s[start]), 3),
                "end_s": round(float(t_s[prev]), 3),
                "count": int(np.sum(mask[start:prev + 1])),
            })
            start = cur
            prev = cur
    events.append({
        "start_s": round(float(t_s[start]), 3),
        "end_s": round(float(t_s[prev]), 3),
        "count": int(np.sum(mask[start:prev + 1])),
    })
    return events


def load_imu_session(csv_path: Path, meta_path: Path) -> ImuSessionData:
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    acc_lsb = float(meta.get("accel_lsb_per_g") or meta.get("mcu_session_meta", {}).get("accel_lsb_per_g") or 4096)
    gyr_lsb_per_1000 = float(
        meta.get("gyro_lsb_per_1000dps")
        or meta.get("mcu_session_meta", {}).get("gyro_lsb_per_1000dps")
        or 32768
    )
    gyr_scale = gyr_lsb_per_1000 / 1000.0
    clip_thr = int(meta.get("mcu_session_meta", {}).get("clip_abs_threshold_lsb") or 32760)
    odr_nominal = float(meta.get("odr_hz") or 200.0)

    sidx_l: List[int] = []
    ts_us_l: List[int] = []
    ts_v_l: List[int] = []
    ax_l: List[int] = []
    ay_l: List[int] = []
    az_l: List[int] = []
    gx_l: List[int] = []
    gy_l: List[int] = []
    gz_l: List[int] = []

    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            sidx_l.append(int(row["sample_index"]))
            ts_us_l.append(int(row["timestamp_us"]))
            ts_v_l.append(int(row["timestamp_valid"]))
            ax_l.append(int(row["ax"]))
            ay_l.append(int(row["ay"]))
            az_l.append(int(row["az"]))
            gx_l.append(int(row["gx"]))
            gy_l.append(int(row["gy"]))
            gz_l.append(int(row["gz"]))

    sample_index = np.asarray(sidx_l, dtype=np.int64)
    ts_us = np.asarray(ts_us_l, dtype=np.int64)
    ts_valid = np.asarray(ts_v_l, dtype=np.uint8)
    ax_raw = np.asarray(ax_l, dtype=np.int32)
    ay_raw = np.asarray(ay_l, dtype=np.int32)
    az_raw = np.asarray(az_l, dtype=np.int32)
    gx_raw = np.asarray(gx_l, dtype=np.int32)
    gy_raw = np.asarray(gy_l, dtype=np.int32)
    gz_raw = np.asarray(gz_l, dtype=np.int32)

    valid_idx = np.flatnonzero(ts_valid == 1)
    if len(valid_idx) >= 2:
        i0 = valid_idx[0]
        i1 = valid_idx[-1]
        ds = float(sample_index[i1] - sample_index[i0])
        dt = float(ts_us[i1] - ts_us[i0]) * 1e-6
        odr_meas = (ds / dt) if (ds > 0 and dt > 0) else odr_nominal
        # Reconstruct monotonic display timeline without altering underlying valid timestamps
        t_anchor = float(ts_us[i0]) * 1e-6 - float(sample_index[i0] - sample_index[0]) / odr_meas
        t_s = np.empty(len(sample_index), dtype=np.float64)
        for k in range(len(sample_index)):
            if ts_valid[k] == 1:
                t_s[k] = float(ts_us[k]) * 1e-6 - t_anchor
            else:
                t_s[k] = float(sample_index[k] - sample_index[0]) / odr_meas
        # Enforce strict monotonic non-decreasing in case of sub-ms jitter
        t_s = np.maximum.accumulate(np.maximum(0.0, t_s))
    else:
        odr_meas = odr_nominal
        t_s = (sample_index - sample_index[0]).astype(np.float64) / odr_meas

    ax_g = ax_raw.astype(np.float64) / acc_lsb
    ay_g = ay_raw.astype(np.float64) / acc_lsb
    az_g = az_raw.astype(np.float64) / acc_lsb
    acc_mag_g = np.sqrt(ax_g * ax_g + ay_g * ay_g + az_g * az_g)

    gx_dps = gx_raw.astype(np.float64) / gyr_scale
    gy_dps = gy_raw.astype(np.float64) / gyr_scale
    gz_dps = gz_raw.astype(np.float64) / gyr_scale
    gyr_mag_dps = np.sqrt(gx_dps * gx_dps + gy_dps * gy_dps + gz_dps * gz_dps)

    acc_clip_mask = (np.abs(ax_raw) >= clip_thr) | (np.abs(ay_raw) >= clip_thr) | (np.abs(az_raw) >= clip_thr)
    gyr_clip_mask = (np.abs(gx_raw) >= clip_thr) | (np.abs(gy_raw) >= clip_thr) | (np.abs(gz_raw) >= clip_thr)

    trial_num = int(meta.get("trial_id") or 0)
    trial_id = f"T{trial_num:03d}" if trial_num > 0 else str(meta.get("stem", ""))[:4]

    return ImuSessionData(
        trial_id=trial_id,
        stem=str(meta.get("stem", csv_path.stem)),
        participant_id=str(meta.get("participant_id", "")),
        csv_path=str(csv_path),
        meta_path=str(meta_path),
        meta=meta,
        t_s=t_s,
        sample_index=sample_index,
        timestamp_valid=ts_valid,
        ax_g=ax_g,
        ay_g=ay_g,
        az_g=az_g,
        acc_mag_g=acc_mag_g,
        gx_dps=gx_dps,
        gy_dps=gy_dps,
        gz_dps=gz_dps,
        gyr_mag_dps=gyr_mag_dps,
        acc_clip_mask=acc_clip_mask,
        gyr_clip_mask=gyr_clip_mask,
        odr_hz=round(odr_meas, 3),
        duration_s=round(float(t_s[-1]) if len(t_s) else 0.0, 3),
        acc_clip_events=_group_mask_intervals(t_s, acc_clip_mask),
        gyr_clip_events=_group_mask_intervals(t_s, gyr_clip_mask),
    )


def detect_imu_running_window(imu: ImuSessionData) -> Tuple[float, float, float, float, float]:
    """
    Detect active gait plateau [active_start, active_end] and trimmed clean steady window
    [steady_start, steady_end], plus dominant wrist-swing cadence (Hz).
    Does NOT treat wrist acceleration peaks as foot-ground contact instants.
    """
    t = imu.t_s
    if len(t) < 200:
        return 0.0, imu.duration_s, 0.0, imu.duration_s, 0.0

    # Sliding 0.5s window dynamic acceleration energy (std of |a|)
    win = max(40, int(round(0.5 * imu.odr_hz)))
    step = max(10, int(round(0.1 * imu.odr_hz)))
    centers: List[float] = []
    stds: List[float] = []
    for i in range(0, len(t) - win, step):
        seg = imu.acc_mag_g[i:i + win]
        centers.append(float(0.5 * (t[i] + t[i + win - 1])))
        stds.append(float(np.std(seg)))
    c_arr = np.asarray(centers, dtype=np.float64)
    s_arr = np.asarray(stds, dtype=np.float64)

    # High-energy sustained running threshold (above standing ~0.05g and gentle walking ~0.2-0.3g)
    peak_p85 = float(np.percentile(s_arr, 85)) if len(s_arr) else 0.5
    thr = max(0.32, min(0.55, 0.42 * peak_p85))
    run_mask = s_arr >= thr

    # Smooth small dips (< 0.8s) inside sustained running
    if np.any(run_mask):
        idx = np.flatnonzero(run_mask)
        best_s, best_e = int(idx[0]), int(idx[0])
        cur_s, cur_e = int(idx[0]), int(idx[0])
        for k in idx[1:]:
            if c_arr[k] - c_arr[cur_e] <= 1.2:
                cur_e = int(k)
            else:
                if (c_arr[cur_e] - c_arr[cur_s]) > (c_arr[best_e] - c_arr[best_s]):
                    best_s, best_e = cur_s, cur_e
                cur_s, cur_e = int(k), int(k)
        if (c_arr[cur_e] - c_arr[cur_s]) > (c_arr[best_e] - c_arr[best_s]):
            best_s, best_e = cur_s, cur_e
        active_start = float(c_arr[best_s])
        active_end = float(c_arr[best_e])
    else:
        active_start = 5.0
        active_end = max(5.0, imu.duration_s - 5.0)

    # Trim ramp-up (+3.5s) and cool-down (-2.5s) for Foot Strike steady plateau
    steady_start = min(active_end, active_start + 3.5)
    steady_end = max(steady_start, active_end - 2.5)

    # Exclude all clipping events (+1.2s safety margin around clipping)
    for ev in imu.acc_clip_events + imu.gyr_clip_events:
        cs, ce = float(ev["start_s"]) - 1.2, float(ev["end_s"]) + 1.2
        if cs <= steady_start <= ce:
            steady_start = max(steady_start, ce)
        elif cs <= steady_end <= ce or (steady_start < cs and ce > steady_end - 5.0):
            steady_end = min(steady_end, cs)

    # Estimate dominant frequency in steady region (FFT on |a| - mean(|a|))
    m_steady = (t >= steady_start) & (t <= steady_end)
    cadence_hz = 0.0
    if int(np.sum(m_steady)) >= 400:
        sig = imu.acc_mag_g[m_steady]
        sig = sig - np.mean(sig)
        freqs = np.fft.rfftfreq(len(sig), d=1.0 / imu.odr_hz)
        spec = np.abs(np.fft.rfft(sig))
        band = (freqs >= 1.8) & (freqs <= 4.5)
        if np.any(band):
            bf = freqs[band]
            bs = spec[band]
            cadence_hz = float(bf[int(np.argmax(bs))])

    return (
        round(active_start, 2),
        round(active_end, 2),
        round(steady_start, 2),
        round(steady_end, 2),
        round(cadence_hz, 3),
    )


def estimate_steps_imu(
    imu: ImuSessionData,
    t_start_s: float,
    t_end_s: float,
    cadence_hint_hz: float = 2.8,
) -> Dict[str, Any]:
    """
    Semi-automatic step counter using bandpass-filtered dynamic |a|.
    Note: treadmill arm swing amplitude/phase differs per runner; returns estimated stride/step count
    for comparison against video audit (especially T058-T062).
    """
    mask = (imu.t_s >= float(t_start_s)) & (imu.t_s <= float(t_end_s))
    if int(np.sum(mask)) < int(2.0 * imu.odr_hz):
        return {
            "estimated_steps_arm_cycle_2x": 0,
            "estimated_abs_peaks": 0,
            "stride_cycles": 0,
            "dominant_cadence_spm": 0.0,
            "dominant_cadence_hz": 0.0,
            "interval_s": 0.0,
            "method": "INSUFFICIENT_SAMPLES",
        }

    sig = imu.acc_mag_g[mask]
    sig = sig - np.mean(sig)
    fs = imu.odr_hz
    sos = butter(4, [1.0, 4.5], btype="bandpass", fs=fs, output="sos")
    filt = sosfiltfilt(sos, sig)

    # Running wrist cycle usually tracks ipsilateral stride (~1.3-1.6 Hz) or double-step harmonic (~2.5-3.2 Hz).
    # Measure spectral energy at f0 (step ~2.2-3.5 Hz) vs f0/2 (arm swing stride ~1.1-1.75 Hz).
    freqs = np.fft.rfftfreq(len(filt), d=1.0 / fs)
    spec = np.abs(np.fft.rfft(filt))
    b_stride = (freqs >= 1.1) & (freqs <= 1.75)
    b_step = (freqs >= 2.2) & (freqs <= 3.6)
    e_stride = float(np.max(spec[b_stride])) if np.any(b_stride) else 0.0
    e_step = float(np.max(spec[b_step])) if np.any(b_step) else 0.0

    # Arm swing on wrist typically peaks at 1x stride (~1.4 Hz) -> 2 steps per arm cycle.
    f_stride = float(freqs[b_stride][int(np.argmax(spec[b_stride]))]) if np.any(b_stride) else 1.4
    min_dist_stride = max(10, int(0.65 * fs / max(f_stride, 1.0)))
    stride_peaks, _ = find_peaks(filt, distance=min_dist_stride, prominence=max(0.15, 0.25 * float(np.std(filt))))

    # Also detect 2x peaks directly when bilateral coupling strong
    min_dist_step = max(8, int(0.23 * fs))
    step_peaks, _ = find_peaks(np.abs(filt), distance=min_dist_step, prominence=max(0.20, 0.35 * float(np.std(filt))))

    dur = max(0.1, float(imu.t_s[mask][-1] - imu.t_s[mask][0]))
    steps_from_arm_cycles = int(len(stride_peaks) * 2)
    dom_freq = float(freqs[b_step][int(np.argmax(spec[b_step]))]) if (e_step > e_stride and np.any(b_step)) else f_stride * 2.0

    return {
        "estimated_steps_arm_cycle_2x": steps_from_arm_cycles,
        "estimated_abs_peaks": int(len(step_peaks)),
        "stride_cycles": int(len(stride_peaks)),
        "dominant_cadence_spm": round(dom_freq * 60.0, 1),
        "dominant_cadence_hz": round(dom_freq, 3),
        "interval_s": round(dur, 2),
        "method": "BANDPASS_1_4P5HZ_ARM_STRIDE_2X",
    }


def _probe_video_boundary_energy(
    cap: cv2.VideoCapture,
    vmeta: VideoMetadata,
    t_center_s: float,
    half_window_s: float = 5.0,
    step_s: float = 1.0,
) -> Tuple[np.ndarray, np.ndarray]:
    """Probe motion energy only around predicted onset/offset (avoids decoding full 4K video)."""
    t_lo = max(0.2, float(t_center_s) - half_window_s)
    t_hi = min(max(0.3, vmeta.duration_s - 0.3), float(t_center_s) + half_window_s)
    if t_hi <= t_lo:
        return np.asarray([], dtype=np.float64), np.asarray([], dtype=np.float64)

    times: List[float] = []
    energies: List[float] = []
    probe_times = np.arange(t_lo, t_hi + 0.01, step_s)
    for t_probe in probe_times:
        f_idx = vmeta.nearest_frame(float(t_probe))
        if f_idx + 5 >= vmeta.frame_count:
            continue
        cap.set(cv2.CAP_PROP_POS_FRAMES, float(f_idx))
        ok1, f1 = cap.read()
        for _ in range(3):
            cap.grab()
        ok2, f2 = cap.retrieve()
        if not ok1 or not ok2 or f1 is None or f2 is None:
            continue
        h, w = f1.shape[:2]
        # Foot/leg center-lower treadmill ROI
        y0, y1 = int(h * 0.50), int(h * 0.92)
        x0, x1 = int(w * 0.15), int(w * 0.85)
        r1 = cv2.resize(f1[y0:y1, x0:x1], (140, 72), interpolation=cv2.INTER_AREA)
        r2 = cv2.resize(f2[y0:y1, x0:x1], (140, 72), interpolation=cv2.INTER_AREA)
        g1 = cv2.cvtColor(r1, cv2.COLOR_BGR2GRAY).astype(np.float32)
        g2 = cv2.cvtColor(r2, cv2.COLOR_BGR2GRAY).astype(np.float32)
        times.append(vmeta.pts_at(f_idx))
        energies.append(float(np.mean(np.abs(g2 - g1))))

    return np.asarray(times, dtype=np.float64), np.asarray(energies, dtype=np.float64)


def propose_video_imu_sync(
    imu: ImuSessionData,
    video_path: Optional[Path],
    manifest_row: Dict[str, str],
    compute_video_motion: bool = True,
) -> SyncProposal:
    """
    Compute segment-level Video <-> IMU offset, optional drift, steady segment bounds
    (excluding warmup, cooldown, and clipping), and 5 representative 10/30/50/70/90% anchors.
    """
    active_s, active_e, steady_s, steady_e, cadence_hz = detect_imu_running_window(imu)
    steps_steady = estimate_steps_imu(imu, steady_s, steady_e, cadence_hint_hz=cadence_hz or 2.8)
    steps_active = estimate_steps_imu(imu, active_s, active_e, cadence_hint_hz=cadence_hz or 2.8)
    steps_full = estimate_steps_imu(imu, 0.0, imu.duration_s, cadence_hint_hz=cadence_hz or 2.8)
    clip_ranges = [[e["start_s"], e["end_s"]] for e in (imu.acc_clip_events + imu.gyr_clip_events)]

    if video_path is None or not video_path.exists():
        return SyncProposal(
            trial_id=imu.trial_id,
            imu_start_s=steady_s,
            imu_end_s=steady_e,
            video_start_s=0.0,
            video_end_s=0.0,
            offset_s=0.0,
            drift_s_per_s=0.0,
            sync_confidence="NO_VIDEO",
            sync_method="NONE",
            imu_active_start_s=active_s,
            imu_active_end_s=active_e,
            video_gait_onset_s=None,
            video_gait_offset_s=None,
            excluded_clip_ranges_s=clip_ranges,
            rep_clips_pct=[],
            cadence_hz=cadence_hz,
            estimated_steps_steady=int(steps_steady.get("estimated_steps_arm_cycle_2x", 0)),
            estimated_steps_active=int(steps_active.get("estimated_steps_arm_cycle_2x", 0)),
            estimated_steps_full=int(steps_full.get("estimated_steps_arm_cycle_2x", 0)),
            notes="DRAFT khong co video",
        )

    vmeta = read_video_metadata(video_path)

    # Wall-clock delta_start = video_start_local - imu_start_local
    # Meaning: a physical moment at t_video_s corresponds to t_imu_s = t_video_s + offset_s
    wall_offset_s = float(manifest_row.get("delta_start_s") or 0.0)
    if not manifest_row.get("delta_start_s"):
        try:
            imu_dt = datetime.fromisoformat(str(manifest_row.get("imu_start_local") or imu.meta.get("start_wall_iso", "")).replace("Z", "+00:00"))
            vid_dt = datetime.fromisoformat(vmeta.video_start_local)
            wall_offset_s = (vid_dt - imu_dt).total_seconds()
        except Exception:
            wall_offset_s = 0.0

    offset_s = wall_offset_s
    drift_s_per_s = 0.0
    sync_conf = "WALL_CLOCK_ONLY"
    sync_method = "WALL_CLOCK_BASELINE"
    vid_onset: Optional[float] = None
    vid_offset: Optional[float] = None

    if compute_video_motion and vmeta.frame_count > 120:
        cap = cv2.VideoCapture(str(video_path))
        if cap.isOpened():
            cap.set(cv2.CAP_PROP_ORIENTATION_AUTO, 1.0)
            onset_guess_v = max(1.0, active_s - wall_offset_s)
            offset_guess_v = active_e - wall_offset_s

            vt_on, ve_on = _probe_video_boundary_energy(cap, vmeta, onset_guess_v, half_window_s=4.5, step_s=1.0)
            if len(ve_on) >= 5:
                v_thr_on = max(3.5, 0.50 * float(np.percentile(ve_on, 80)))
                # First index where >=2 consecutive probes are active
                for k in range(len(ve_on) - 1):
                    if ve_on[k] >= v_thr_on and ve_on[k + 1] >= v_thr_on:
                        vid_onset = round(float(vt_on[k]), 2)
                        break

            if offset_guess_v < (vmeta.duration_s - 1.5):
                vt_off, ve_off = _probe_video_boundary_energy(cap, vmeta, offset_guess_v, half_window_s=4.5, step_s=1.0)
                if len(ve_off) >= 5:
                    v_thr_off = max(3.5, 0.50 * float(np.percentile(ve_off, 80)))
                    for k in range(len(ve_off) - 1, 0, -1):
                        if ve_off[k] >= v_thr_off and ve_off[k - 1] >= v_thr_off:
                            vid_offset = round(float(vt_off[k]), 2)
                            break
            cap.release()

        # QuickTime creationdate is 1s-quantized so genuine onset/offset deltas lie within +-2.2s of wall_offset_s.
        # Avoid fitting unphysical >0.5% linear drift from +-1s gait-envelope cues (keep drift=0.0 until 3-Tap).
        has_valid_onset = vid_onset is not None and abs((active_s - vid_onset) - wall_offset_s) <= 2.2
        has_valid_end = vid_offset is not None and abs((active_e - vid_offset) - wall_offset_s) <= 2.2

        if has_valid_onset and has_valid_end and (vid_offset - vid_onset) > 30.0:  # type: ignore[operator]
            off_start = active_s - vid_onset  # type: ignore[operator]
            off_end = active_e - vid_offset  # type: ignore[operator]
            raw_drift = (off_end - off_start) / (vid_offset - vid_onset)  # type: ignore[operator]
            if abs(off_end - off_start) <= 1.8 and abs(raw_drift) <= 0.005:
                offset_s = round(off_start, 3)
                drift_s_per_s = round(raw_drift, 6)
            else:
                offset_s = round(0.5 * (off_start + off_end), 3)
                drift_s_per_s = 0.0
            sync_conf = "SEGMENT_HIGH"
            sync_method = "WALL_CLOCK_PLUS_GAIT_ONSET_OFFSET"
        elif has_valid_onset:
            offset_s = round(active_s - vid_onset, 3)  # type: ignore[operator]
            sync_conf = "SEGMENT_MED"
            sync_method = "WALL_CLOCK_PLUS_GAIT_ONSET"
        elif has_valid_end:
            offset_s = round(active_e - vid_offset, 3)  # type: ignore[operator]
            sync_conf = "SEGMENT_MED"
            sync_method = "WALL_CLOCK_PLUS_GAIT_OFFSET"

    # Clamp steady [imu_start_s, imu_end_s] strictly inside overlapping video coverage [offset_s + 0.5, offset_s + vid_dur - 0.5]
    cov_imu_min = max(0.0, offset_s + 0.5)
    cov_imu_max = min(imu.duration_s, offset_s + vmeta.duration_s - 0.5)
    rec_imu_s = round(max(steady_s, cov_imu_min), 2)
    rec_imu_e = round(min(steady_e, cov_imu_max), 2)
    if rec_imu_e <= rec_imu_s:
        rec_imu_s = round(cov_imu_min, 2)
        rec_imu_e = round(max(cov_imu_min + 1.0, cov_imu_max), 2)

    rec_vid_s = round(max(0.0, (rec_imu_s - offset_s) / (1.0 + drift_s_per_s)), 3)
    rec_vid_e = round(min(vmeta.duration_s, (rec_imu_e - offset_s) / (1.0 + drift_s_per_s)), 3)

    # 5 representative checkpoints at 10%, 30%, 50%, 70%, 90% of steady running interval
    rep_clips: List[Dict[str, Any]] = []
    span_imu = max(0.1, rec_imu_e - rec_imu_s)
    for pct in (10, 30, 50, 70, 90):
        t_i = rec_imu_s + (pct / 100.0) * span_imu
        t_v = max(0.0, min(vmeta.duration_s, (t_i - offset_s) / (1.0 + drift_s_per_s)))
        f_idx = vmeta.nearest_frame(t_v)
        rep_clips.append({
            "pct": pct,
            "t_imu_s": round(t_i, 3),
            "t_video_s": round(vmeta.pts_at(f_idx), 3),
            "frame_idx": int(f_idx),
        })

    return SyncProposal(
        trial_id=imu.trial_id,
        imu_start_s=rec_imu_s,
        imu_end_s=rec_imu_e,
        video_start_s=rec_vid_s,
        video_end_s=rec_vid_e,
        offset_s=round(offset_s, 3),
        drift_s_per_s=round(drift_s_per_s, 6),
        sync_confidence=sync_conf,
        sync_method=sync_method,
        imu_active_start_s=active_s,
        imu_active_end_s=active_e,
        video_gait_onset_s=vid_onset,
        video_gait_offset_s=vid_offset,
        excluded_clip_ranges_s=clip_ranges,
        rep_clips_pct=rep_clips,
        cadence_hz=cadence_hz,
        estimated_steps_steady=int(steps_steady.get("estimated_steps_arm_cycle_2x", 0)),
        estimated_steps_active=int(steps_active.get("estimated_steps_arm_cycle_2x", 0)),
        estimated_steps_full=int(steps_full.get("estimated_steps_arm_cycle_2x", 0)),
        notes=f"Auto-sync ({sync_method}); PTS source={vmeta.pts_source}; rot={vmeta.rotation_deg}",
    )


def build_decimated_imu_series(imu: ImuSessionData, target_hz: float = 20.0) -> Dict[str, Any]:
    """Return lightweight 20 Hz waveform arrays for responsive browser timeline rendering."""
    stride = max(1, int(round(imu.odr_hz / target_hz)))
    idx = np.arange(0, len(imu.t_s), stride)
    return {
        "t_s": np.round(imu.t_s[idx], 3).tolist(),
        "acc_mag_g": np.round(imu.acc_mag_g[idx], 3).tolist(),
        "gyr_mag_dps": np.round(imu.gyr_mag_dps[idx], 1).tolist(),
        "ax_g": np.round(imu.ax_g[idx], 3).tolist(),
        "ay_g": np.round(imu.ay_g[idx], 3).tolist(),
        "az_g": np.round(imu.az_g[idx], 3).tolist(),
        "odr_hz": imu.odr_hz,
        "duration_s": imu.duration_s,
        "acc_clip_events": imu.acc_clip_events,
        "gyr_clip_events": imu.gyr_clip_events,
    }
