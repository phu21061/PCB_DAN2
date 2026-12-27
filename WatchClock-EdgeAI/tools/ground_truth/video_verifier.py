"""Full-segment independent Video AI Reviewer & Dual-Pass Step Counter (TASK 1 & TASK 2)."""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor, as_completed
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

import cv2
import numpy as np
from PIL import Image, ImageDraw
from scipy.signal import butter, find_peaks, savgol_filter, sosfiltfilt

from .store import GroundTruthStore
from .video_pts import read_video_metadata


def _auto_detect_foot_roi(frames_arr: np.ndarray, trial_id: str = "") -> Tuple[float, float, float, float]:
    n = min(len(frames_arr), 120)
    sub = frames_arr[:n]
    mot = np.mean(np.abs(np.diff(sub, axis=0)), axis=0)
    rng = np.percentile(sub, 92, axis=0) - np.percentile(sub, 10, axis=0)
    # Require BOTH sustained pixel range AND high motion (suppresses static bright backpack/wall on T065)
    score = rng * (mot > np.percentile(mot, 80))

    h, w = frames_arr.shape[1], frames_arr.shape[2]
    if trial_id == "T065":
        # T065 landscape upright: runner legs occupy bottom-center-left [y:0.60..0.98, x:0.20..0.75], backpack at x>0.78
        score[:int(0.58 * h), :] = 0.0
        score[:, int(0.75 * w):] = 0.0
    yc = int(np.argmax(np.mean(score, axis=1)))
    xc = int(np.argmax(np.mean(score, axis=0)))

    y0 = max(0.0, (yc - 0.14 * h) / h)
    y1 = min(1.0, (yc + 0.11 * h) / h)
    x0 = max(0.0, (xc - 0.28 * w) / w)
    x1 = min(1.0, (xc + 0.28 * w) / w)
    return (round(y0, 3), round(y1, 3), round(x0, 3), round(x1, 3))


def _match_step_events(t1: List[float], t2: List[float], tol_s: float = 0.14) -> Dict[str, Any]:
    """Greedy sorted 1-to-1 temporal event matching between Pass 1 and Pass 2."""
    i, j = 0, 0
    matched: List[float] = []
    only1: List[float] = []
    only2: List[float] = []
    while i < len(t1) and j < len(t2):
        dt = t1[i] - t2[j]
        if abs(dt) <= tol_s:
            matched.append(round(0.5 * (t1[i] + t2[j]), 3))
            i += 1
            j += 1
        elif dt < -tol_s:
            only1.append(t1[i])
            i += 1
        else:
            only2.append(t2[j])
            j += 1
    while i < len(t1):
        only1.append(t1[i])
        i += 1
    while j < len(t2):
        only2.append(t2[j])
        j += 1
    denom = max(len(t1), len(t2), 1)
    return {
        "matched_count": len(matched),
        "matched_times_s": matched,
        "only_pass1_s": only1,
        "only_pass2_s": only2,
        "agreement_pct": round(100.0 * len(matched) / denom, 2),
    }


def _estimate_shoe_pitch_at_frames(
    fg_roi: np.ndarray,
    land_indices: List[int],
) -> Dict[str, Any]:
    diffs: List[float] = []
    w = fg_roi.shape[2]
    for idx in land_indices:
        k = max(0, idx - 1)
        patch = fg_roi[k]
        thr = max(18.0, 0.45 * float(np.max(patch)))
        ys, xs = np.where(patch >= thr)
        if len(xs) < 25:
            continue
        x_min, x_max = int(np.min(xs)), int(np.max(xs))
        if (x_max - x_min) > int(0.45 * w):
            left_m = xs <= (x_min + int(0.35 * w))
            right_m = xs >= (x_max - int(0.35 * w))
            m_use = left_m if (np.any(left_m) and (not np.any(right_m) or np.mean(ys[left_m]) >= np.mean(ys[right_m]))) else right_m
            xs_u, ys_u = xs[m_use], ys[m_use]
        else:
            xs_u, ys_u = xs, ys
        if len(xs_u) < 15:
            continue
        x_mid = float(np.median(xs_u))
        m_left = xs_u <= x_mid
        m_right = xs_u > x_mid
        if not np.any(m_left) or not np.any(m_right):
            continue
        y_left_bot = float(np.percentile(ys_u[m_left], 85))
        y_right_bot = float(np.percentile(ys_u[m_right], 85))
        diffs.append(y_right_bot - y_left_bot)

    if not diffs:
        return {"n_measured": 0, "mean_right_minus_left_px": 0.0, "frac_pos": 0.0, "frac_neg": 0.0}
    arr_d = np.asarray(diffs, dtype=np.float64)
    return {
        "n_measured": int(len(arr_d)),
        "mean_right_minus_left_px": round(float(np.mean(arr_d)), 3),
        "std_px": round(float(np.std(arr_d)), 3),
        "frac_pos": round(float(np.mean(arr_d > 0.4)), 3),
        "frac_neg": round(float(np.mean(arr_d < -0.4)), 3),
        "half1_mean": round(float(np.mean(arr_d[:len(arr_d)//2])), 3) if len(arr_d) >= 4 else 0.0,
        "half2_mean": round(float(np.mean(arr_d[len(arr_d)//2:])), 3) if len(arr_d) >= 4 else 0.0,
    }


def analyze_single_trial(task_args: Tuple[str, str, float, float, str, str]) -> Dict[str, Any]:
    """Single-pass sequential decoder: zero post-loop keyframe seeks."""
    trial_id, video_path_s, vid_start_s, vid_end_s, sheet_out_s, _ = task_args
    vp = Path(video_path_s)
    vmeta = read_video_metadata(vp)

    f0 = vmeta.nearest_frame(vid_start_s)
    f1 = vmeta.nearest_frame(vid_end_s)
    span_frames = max(1, f1 - f0)

    # Pre-select 12 evenly spaced checkpoint neighborhoods (no seeking needed later!)
    checkpoints_rel = [int(round(q * span_frames)) for q in np.linspace(0.06, 0.94, 12)]
    ckpt_windows = {c: [] for c in checkpoints_rel}

    # Use FFMPEG with ORIENTATION_AUTO=0 for rot!=0 (e.g. T065) because MSMF ignores ORIENTATION_AUTO=0
    if vmeta.rotation_deg != 0:
        cap = cv2.VideoCapture(str(vp), cv2.CAP_FFMPEG)
    else:
        cap = cv2.VideoCapture(str(vp), cv2.CAP_MSMF)
        if not cap.isOpened():
            cap = cv2.VideoCapture(str(vp))
    if not cap.isOpened():
        raise RuntimeError(f"Cannot open {vp}")
    # ORIENTATION_AUTO=0 avoids T065 sideways double-rotation (verified upright landscape)
    cap.set(cv2.CAP_PROP_ORIENTATION_AUTO, 0.0)
    cap.set(cv2.CAP_PROP_POS_FRAMES, float(f0))

    stride = max(1, int(round(vmeta.fps_mean / 30.0)))
    frames: List[np.ndarray] = []
    pts_list: List[float] = []
    rgb_cache: Dict[int, np.ndarray] = {}

    for rel_i in range(0, span_frames + 1):
        ok = cap.grab()
        if not ok:
            break
        need_ckpt = any(abs(rel_i - c) <= 10 for c in checkpoints_rel)
        if rel_i % stride == 0 or need_ckpt:
            ok2, fr = cap.retrieve()
            if not ok2 or fr is None:
                continue
            if rel_i % stride == 0:
                sm = cv2.resize(fr, (240, 135), interpolation=cv2.INTER_AREA)
                frames.append(cv2.cvtColor(sm, cv2.COLOR_BGR2GRAY).astype(np.float32))
                pts_list.append(vmeta.pts_at(f0 + rel_i))
            if need_ckpt and rel_i % stride == 0:
                # Store compact 480x270 BGR frame only inside the 12 tiny windows (~2.5 MB RAM peak)
                rgb_cache[len(frames) - 1] = cv2.resize(fr, (480, 270), interpolation=cv2.INTER_AREA)

    cap.release()

    arr = np.stack(frames, axis=0)
    ts = np.asarray(pts_list, dtype=np.float64)
    dt_med = float(np.median(np.diff(ts)))
    fs = 1.0 / max(1e-4, dt_med)
    dur_s = float(ts[-1] - ts[0])

    roi_norm = _auto_detect_foot_roi(arr, trial_id=trial_id)
    h, w = arr.shape[1], arr.shape[2]
    ry0 = max(0, min(h - 6, int(round(roi_norm[0] * h))))
    ry1 = max(ry0 + 6, min(h, int(round(roi_norm[1] * h))))
    rx0 = max(0, min(w - 6, int(round(roi_norm[2] * w))))
    rx1 = max(rx0 + 6, min(w, int(round(roi_norm[3] * w))))
    roi = arr[:, ry0:ry1, rx0:rx1]

    # --- PASS 1: Motion Frame-Difference Bandpass [1.9, 4.4] Hz ---
    fdiff = np.mean(np.abs(np.diff(roi, axis=0, prepend=roi[:1])), axis=(1, 2))
    s1 = fdiff - np.mean(fdiff)
    s1 /= max(1e-5, float(np.std(s1)))
    freqs = np.fft.rfftfreq(len(s1), d=1.0 / fs)
    spec1 = np.abs(np.fft.rfft(s1))
    b1 = (freqs >= 2.0) & (freqs <= 4.2)
    f_step1 = float(freqs[b1][int(np.argmax(spec1[b1]))])
    snr1 = float(np.max(spec1[b1]) / (np.median(spec1[b1]) + 1e-6))

    sos1 = butter(3, [max(1.85, f_step1 - 0.75), min(min(4.6, 0.45 * fs), f_step1 + 0.85)], btype="bandpass", fs=fs, output="sos")
    filt1 = sosfiltfilt(sos1, s1)
    pks1, _ = find_peaks(filt1, distance=max(4, int(round(0.60 * fs / f_step1))), prominence=max(0.25, 0.35 * float(np.std(filt1))))
    t_pass1 = [round(float(ts[int(p)]), 3) for p in pks1]

    # --- PASS 2: Independent Spatial Foreground Bottom-Belt Contact Strip ---
    bg = np.percentile(roi, 20, axis=0)
    fg = np.maximum(0.0, roi - bg)
    bot_strip = fg[:, int(fg.shape[1] * 0.40):, :]
    fg_sig = np.mean(bot_strip, axis=(1, 2))
    s2 = fg_sig - np.mean(fg_sig)
    s2 /= max(1e-5, float(np.std(s2)))
    sos2 = butter(3, 1.85, btype="highpass", fs=fs, output="sos")
    hp2 = sosfiltfilt(sos2, s2)
    hp2_sm = savgol_filter(hp2, window_length=5, polyorder=2)
    spec2 = np.abs(np.fft.rfft(hp2_sm))
    f_step2 = float(freqs[b1][int(np.argmax(spec2[b1]))])
    snr2 = float(np.max(spec2[b1]) / (np.median(spec2[b1]) + 1e-6))
    pks2, _ = find_peaks(hp2_sm, distance=max(4, int(round(0.58 * fs / f_step2))), prominence=max(0.22, 0.32 * float(np.std(hp2_sm))))
    t_pass2 = [round(float(ts[int(p)]), 3) for p in pks2]

    match_res = _match_step_events(t_pass1, t_pass2, tol_s=0.14)
    m_times = match_res["matched_times_s"]
    dts = np.diff(m_times) if len(m_times) > 2 else np.asarray([0.35])
    med_dt = float(np.median(dts))
    gap_outliers = [round(float(0.5 * (m_times[k] + m_times[k + 1])), 2) for k in range(len(dts)) if dts[k] > 1.65 * med_dt]

    matched_idx = [int(np.argmin(np.abs(ts - mt))) for mt in m_times]
    pitch_stats = _estimate_shoe_pitch_at_frames(fg, matched_idx)

    # Build visual landing sheet strictly from cached rgb_cache (zero disk seeks!)
    sheet_path = Path(sheet_out_s)
    sheet_path.parent.mkdir(parents=True, exist_ok=True)
    cached_keys = sorted(rgb_cache.keys())
    thumbs: List[Image.Image] = []
    if cached_keys:
        # Pick 12 matched landings closest to available rgb_cache windows
        sample_m_idx = []
        for q in np.linspace(0.06, 0.94, 12):
            target_k = int(round(q * (len(arr) - 1)))
            if matched_idx:
                best_m = min(matched_idx, key=lambda mi: abs(mi - target_k))
                if best_m - 1 in rgb_cache and best_m in rgb_cache and best_m + 1 in rgb_cache:
                    sample_m_idx.append(best_m)
                else:
                    # fallback to nearest triple in rgb_cache
                    valid_ck = [k for k in cached_keys if k - 1 in rgb_cache and k + 1 in rgb_cache]
                    if valid_ck:
                        sample_m_idx.append(min(valid_ck, key=lambda ck: abs(ck - target_k)))

        # Crop tightly around foot ROI inside 480x270 image
        cy0 = max(0, int(round((roi_norm[0] - 0.04) * 270)))
        cy1 = min(270, int(round((roi_norm[1] + 0.04) * 270)))
        cx0 = max(0, int(round(max(0.0, roi_norm[2] - 0.04) * 480)))
        cx1 = min(480, int(round(min(1.0, roi_norm[3] + 0.04) * 480)))

        for s_k in sample_m_idx[:12]:
            for df, tag in [(-1, "-33ms"), (0, "0ms"), (1, "+33ms")]:
                fr_c = rgb_cache[s_k + df][cy0:cy1, cx0:cx1]
                th = cv2.resize(fr_c, (180, max(72, int(round(180 * fr_c.shape[0] / fr_c.shape[1])))), interpolation=cv2.INTER_AREA)
                im = Image.fromarray(cv2.cvtColor(th, cv2.COLOR_BGR2RGB))
                dr = ImageDraw.Draw(im)
                dr.rectangle([0, 0, 128, 15], fill=(0, 0, 0))
                dr.text((2, 1), f"{ts[s_k + df]:.2f}s {tag}", fill=(255, 255, 0))
                thumbs.append(im)

    if thumbs:
        cols = 6
        tw, th_px = thumbs[0].size
        rows = (len(thumbs) + cols - 1) // cols
        sheet = Image.new("RGB", (cols * tw, rows * th_px))
        for idx_t, im_t in enumerate(thumbs):
            sheet.paste(im_t, ((idx_t % cols) * tw, (idx_t // cols) * th_px))
        sheet.save(sheet_path, quality=86)

    # --- Stability / active-foot fraction across 2s chunks (catches warmup/cooldown/camera pan like T052@105s) ---
    chunk_len = max(10, int(round(2.0 * fs)))
    chunk_energies = []
    for ci in range(0, len(fdiff) - chunk_len + 1, chunk_len):
        chunk_energies.append((round(float(ts[ci]), 2), round(float(ts[min(len(ts) - 1, ci + chunk_len - 1)]), 2), float(np.mean(fdiff[ci:ci + chunk_len]))))
    med_e = float(np.median([x[2] for x in chunk_energies])) if chunk_energies else 1.0
    low_chunks = [c for c in chunk_energies if c[2] < 0.45 * med_e]

    return {
        "trial_id": trial_id,
        "video_start_s": round(float(ts[0]), 3),
        "video_end_s": round(float(ts[-1]), 3),
        "duration_s": round(dur_s, 3),
        "fps_sampled": round(fs, 2),
        "roi_norm": list(roi_norm),
        "low_motion_chunks": low_chunks,
        "pass1_fdiff": {
            "count": len(t_pass1),
            "f_step_hz": round(f_step1, 3),
            "cadence_spm": round(len(t_pass1) / dur_s * 60.0, 1),
            "snr": round(snr1, 2),
            "times_s": t_pass1,
        },
        "pass2_fg": {
            "count": len(t_pass2),
            "f_step_hz": round(f_step2, 3),
            "cadence_spm": round(len(t_pass2) / dur_s * 60.0, 1),
            "snr": round(snr2, 2),
            "times_s": t_pass2,
        },
        "dual_pass_match": {
            "matched_count": match_res["matched_count"],
            "agreement_pct": match_res["agreement_pct"],
            "only_pass1_count": len(match_res["only_pass1_s"]),
            "only_pass2_count": len(match_res["only_pass2_s"]),
            "only_pass1_s": match_res["only_pass1_s"][:15],
            "only_pass2_s": match_res["only_pass2_s"][:15],
            "median_step_dt_s": round(med_dt, 4),
            "gap_outliers_s": gap_outliers,
            "matched_times_s": m_times,
        },
        "pitch_stats": pitch_stats,
        "sheet_path": str(sheet_path),
    }


def run_batch_all_15(
    dataset_root: Path,
    out_dir: Path,
    max_workers: int = 1,
    trial_filter: set[str] | None = None,
) -> Dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    out_json = out_dir / "batch_15_video_review.json"
    results: Dict[str, Any] = {}
    if out_json.exists():
        try:
            results = json.loads(out_json.read_text(encoding="utf-8"))
        except Exception:
            results = {}

    store = GroundTruthStore(dataset_root=dataset_root)
    tasks = []
    for t in store.list_trials():
        tid = t["trial_id"]
        if not t["has_video"]:
            continue
        if trial_filter is not None and tid not in trial_filter:
            continue
        if tid in results and Path(results[tid].get("sheet_path", "")).exists():
            continue
        detail = store.get_trial_detail(tid)
        vp = store.get_video_path(tid)
        seg0 = detail["annotation"]["segments"][0]
        tasks.append((
            tid,
            str(vp),
            float(seg0["video_start_s"]),
            float(seg0["video_end_s"]),
            str(out_dir / f"{tid}_landings.jpg"),
            detail["annotation"]["intended_label"],
        ))

    if max_workers <= 1:
        for tk in tasks:
            tid = tk[0]
            res = analyze_single_trial(tk)
            results[tid] = res
            out_json.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
            print(
                f"[{tid}] dur={res['duration_s']}s | P1={res['pass1_fdiff']['count']} P2={res['pass2_fg']['count']} "
                f"match={res['dual_pass_match']['matched_count']} ({res['dual_pass_match']['agreement_pct']}%) | "
                f"gaps={len(res['dual_pass_match']['gap_outliers_s'])} | low_chunks={len(res.get('low_motion_chunks', []))} | pitch={res['pitch_stats']}",
                flush=True,
            )
    else:
        with ProcessPoolExecutor(max_workers=max_workers) as pool:
            futs = {pool.submit(analyze_single_trial, tk): tk[0] for tk in tasks}
            for fut in as_completed(futs):
                tid = futs[fut]
                res = fut.result()
                results[tid] = res
                out_json.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
                print(
                    f"[{tid}] dur={res['duration_s']}s | P1={res['pass1_fdiff']['count']} P2={res['pass2_fg']['count']} "
                    f"match={res['dual_pass_match']['matched_count']} ({res['dual_pass_match']['agreement_pct']}%) | "
                    f"gaps={len(res['dual_pass_match']['gap_outliers_s'])} | low_chunks={len(res.get('low_motion_chunks', []))} | pitch={res['pitch_stats']}",
                    flush=True,
                )
    return results
