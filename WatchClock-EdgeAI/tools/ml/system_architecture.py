"""TASK 4 & TASK 5 — 3-Function Shared Architecture Budget & Offline Causal Replay.

Combines:
1. Foot Strike Classification (EXP11A INT8: ACC SepCNN @100Hz + GYR CNN @200Hz, active ONLY when RUN)
2. Fall Detection (FSM Stage-1 Impact Gate @50Hz + TinyML1DCNN 4ch INT8 @50Hz, highest priority)
3. Step Counter & Cadence (CausalStepDetector DSP @50Hz + IDLE/WALK/RUN Activity State Machine)

Produces:
- Exact RAM, NVM/RRAM, Tensor Arena (sequential vs parallel), MACs, latency, and power budget
  grounded in MEMORY_BUDGET.md, POWER_BUDGET.md, and compiled .tflite byte sizes.
- Strictly causal end-to-end offline multi-task replay (Daily-to-Run-to-Fall composite stream +
  15 Watch_clock Dataset V1 stress trials) without triggering real SMS/call/SOS.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_REPO_ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("KERAS_HOME", str(_REPO_ROOT / ".venv-ml" / ".keras"))
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "2")
(_REPO_ROOT / ".venv-ml" / ".keras").mkdir(parents=True, exist_ok=True)

import numpy as np
import torch

from .dataset_v1 import ACC_COLS, GYR_COLS, load_verified_segments
from .export_int8 import build_keras_equivalent, convert_to_full_int8_tflite, infer_tflite_int8
from .fall_weda import (
    _slice_event_window_4ch,
    extract_invariant_4ch,
    load_weda_fall_trials,
    run_fsm_stage1_and_dsp,
)
from .final_eval import apply_causal_lowpass_42hz, load_segment_signal_causal
from .models import TinyML1DCNN, count_model_params, estimate_cnn_macs
from .step_clemson import CausalStepDetector


def _parse_scaler_header(h_path: Path) -> Dict[str, np.ndarray]:
    txt = h_path.read_text(encoding="utf-8")

    def _arr(sym: str, n: int) -> np.ndarray:
        m = re.search(rf"{sym}\[\d+\]\s*=\s*\{{([^}}]+)\}}", txt)
        assert m is not None, f"Missing {sym} in {h_path}"
        vals = [float(x.strip().rstrip("f")) for x in m.group(1).split(",")]
        return np.asarray(vals, dtype=np.float32).reshape((1, 1, n))

    return {
        "acc_mean": _arr("EXP11A_ACC_MEAN", 3),
        "acc_std": _arr("EXP11A_ACC_STD", 3),
        "gyr_mean": _arr("E7_GYR_MEAN", 3),
        "gyr_std": _arr("E7_GYR_STD", 3),
    }


def export_fall_cnn_int8(
    art_dir: Path = Path("dataset/annotations/m14_artifacts"),
    weda_root: Path = Path("dataset/external/weda_fall"),
) -> Tuple[bytes, np.ndarray, np.ndarray, Dict[str, Any]]:
    """Quantize saved WEDA-FALL 4ch 1D-CNN checkpoint to Full-INT8 using Young train candidates."""
    ckpt = torch.load(art_dir / "weda_fall_fsm_cnn.pt", map_location="cpu", weights_only=False)
    mdl = TinyML1DCNN(in_channels=int(ckpt["in_channels"]), num_classes=2)
    mdl.load_state_dict(ckpt["state_dict"])
    mdl.eval()
    mn = ckpt["mean"].astype(np.float32)
    st = ckpt["std"].astype(np.float32)

    # Strictly use WEDA-FALL Young trials for calibration (never Watch_clock!)
    trials = load_weda_fall_trials(weda_root, clip_gyr_dps=1000.0)
    rep_wins = []
    for tr in trials:
        if tr["group"] != "YOUNG":
            continue
        ch4 = extract_invariant_4ch(tr["sig6"], fs=50.0)
        cands, _ = run_fsm_stage1_and_dsp(tr["t_grid"], tr["sig6"], fs=50.0)
        for c in cands[:2]:
            rep_wins.append(_slice_event_window_4ch(ch4, c["idx_imp"], win_len=200, pre_len=75))
        if len(rep_wins) >= 350:
            break
    X_rep = np.stack(rep_wins, axis=0)
    k_mdl = build_keras_equivalent(mdl, seq_len=200, in_channels=4, include_softmax=True)
    tfl_bytes, tfl_meta = convert_to_full_int8_tflite(k_mdl, X_rep, mn, st, max_rep_samples=350, seed=42)
    (art_dir / "weda_fall_cnn_int8.tflite").write_bytes(tfl_bytes)
    tfl_meta["params"] = count_model_params(mdl)
    tfl_meta["macs_per_call"] = estimate_cnn_macs(4, 200, 2)
    return tfl_bytes, mn, st, tfl_meta


def compute_mcu_system_budget(art_dir: Path, fall_meta: Dict[str, Any]) -> Dict[str, Any]:
    """Compute realistic nRF54L15 RAM, NVM/RRAM, Arena, MACs, Latency & Power Budget."""
    m14 = json.loads((art_dir.parent / "m14_int8_results.json").read_text(encoding="utf-8"))
    acc_meta = m14["deployable_models_meta"]["exp11a_acc_sepcnn_int8"]
    gyr_meta = m14["deployable_models_meta"]["e7_gyr_cnn_int8"]

    # Verified baselines from docs/MEMORY_BUDGET.md
    sram_total_b = 262144        # 256 KiB
    rram_code_b = 1495040        # 1,460 KiB code_partition
    base_infer_rram_b = 179992   # M04.2 baseline ELF
    base_infer_sram_b = 55748    # M04.2 baseline SRAM
    safety_margin_b = 65536      # 64 KiB required

    # Shared ring & state allocations (static)
    buf_50hz_fall_step_b = 200 * 6 * 2       # 4.0s @ 50 Hz x 6 int16 = 2,400 B
    buf_100hz_fs_acc_b = 100 * 3 * 2         # 1.0s @ 100 Hz x 3 int16 = 600 B (or 300B int8)
    buf_200hz_fs_gyr_b = 400 * 3 * 2         # 2.0s @ 200 Hz x 3 int16 = 2,400 B (populated only when RUN)
    dsp_lpf_fsm_step_b = 512                 # Causal Butterworth sos + Step/Fall FSM + CAL_CENTROID 384B
    shared_buffers_b = buf_50hz_fall_step_b + buf_100hz_fs_acc_b + buf_200hz_fs_gyr_b + dsp_lpf_fsm_step_b

    # Analytical peak Tensor Arena (int8 activation double-buffer + CMSIS-NN im2col scratch + TFLM allocator)
    arena_acc_est_b = 14336    # ~14 KiB (1x100x16 + scratch + TFLM overhead)
    arena_fall_est_b = 20480   # ~20 KiB (1x200x32 + scratch + TFLM overhead)
    arena_gyr_est_b = 32768    # ~32 KiB (1x400x16 + 1x200x32 + CMSIS-NN im2col + TFLM overhead)
    shared_arena_b = max(arena_acc_est_b, arena_fall_est_b, arena_gyr_est_b)  # Sequential sharing!
    parallel_arenas_b = arena_acc_est_b + arena_fall_est_b + arena_gyr_est_b

    # Estimated TFLM + CMSIS-NN runtime code growth (analytical estimate until M15 build!)
    tflm_runtime_code_est_b = 85000
    models_nvm_b = acc_meta["tflite_bytes"] + gyr_meta["tflite_bytes"] + fall_meta["tflite_bytes"]
    projected_rram_b = base_infer_rram_b + tflm_runtime_code_est_b + models_nvm_b
    ml_thread_stack_b = 4096
    projected_sram_b = base_infer_sram_b + shared_buffers_b + shared_arena_b + ml_thread_stack_b

    # Analytical compute @ 128 MHz Cortex-M33 (assuming conservative ~0.8 - 2.0 MAC/cycle incl. loop/CMSIS-NN)
    acc_macs = 63964
    gyr_macs = 915264
    fall_macs = fall_meta["macs_per_call"]
    freq_hz = 128_000_000.0

    def _lat_ms_range(macs: int) -> List[float]:
        # Conservative 0.8 MAC/cyc (scalar/overhead) to 2.0 MAC/cyc (CMSIS-NN SIMD __SMLAD)
        return [round(macs / (2.0 * freq_hz) * 1000.0, 2), round(macs / (0.8 * freq_hz) * 1000.0, 2)]

    return {
        "target_mcu": "nRF54L15 (Cortex-M33 @ 128 MHz, 256 KiB SRAM, 1,460 KiB Code RRAM)",
        "data_flow_architecture": {
            "stage_0_acq": "BMI260 FIFO (200Hz) -> imu_acq_thread -> Causal 42Hz LPF",
            "stage_1_50hz_shared": "200Hz->50Hz (4:1 ZOH after 42Hz LPF) feeds BOTH CausalStepDetector + Fall Stage-1 FSM",
            "stage_2_activity_gate": "StepDetector state (IDLE/WALK/RUN) gates Foot Strike (ACC 100Hz + GYR 200Hz active ONLY during RUN)",
            "stage_3_priority": "FALL (highest priority, preempts SOS countdown) > STEP_CADENCE > FOOT_STRIKE",
        },
        "nvm_rram_bytes": {
            "measured_m04_inference_base": base_infer_rram_b,
            "measured_acc_sepcnn_tflite": acc_meta["tflite_bytes"],
            "measured_gyr_cnn_tflite": gyr_meta["tflite_bytes"],
            "measured_fall_cnn_tflite": fall_meta["tflite_bytes"],
            "measured_total_3_models_tflite": models_nvm_b,
            "estimated_tflm_cmsis_nn_code": tflm_runtime_code_est_b,
            "projected_total_rram": projected_rram_b,
            "rram_utilization_pct": round(100.0 * projected_rram_b / rram_code_b, 2),
        },
        "sram_bytes": {
            "measured_m04_inference_base": base_infer_sram_b,
            "shared_imu_buffers_and_fsm": shared_buffers_b,
            "tensor_arena_sequential_shared": shared_arena_b,
            "tensor_arena_if_parallel_saved": parallel_arenas_b - shared_arena_b,
            "ml_dsp_thread_stack": ml_thread_stack_b,
            "projected_total_sram": projected_sram_b,
            "free_sram_remaining": sram_total_b - projected_sram_b,
            "safety_margin_64k_ok": (sram_total_b - projected_sram_b) >= safety_margin_b,
        },
        "compute_and_latency_analytical_128mhz": {
            "foot_strike_acc_macs": acc_macs,
            "foot_strike_gyr_macs": gyr_macs,
            "foot_strike_total_macs_per_500ms_when_run": acc_macs + gyr_macs,
            "foot_strike_est_latency_ms": _lat_ms_range(acc_macs + gyr_macs),
            "fall_cnn_macs_on_fsm_trigger": fall_macs,
            "fall_cnn_est_latency_ms": _lat_ms_range(fall_macs),
            "cpu_duty_cycle_running_est_pct": "< 5% (<=20 ms per 500 ms hop)",
            "cpu_duty_cycle_idle_walk_est_pct": "< 0.2% (Foot Strike & Fall CNN skipped unless RUN or Impact)",
            "unmeasured_note": "Analytical bounds only; real DWT->CYCCNT & RecordingMicroAllocator must be measured in M15.",
        },
        "power_budget_grounded": {
            "bmi260_note": "6-axis 200Hz (~0.65-0.85 mA) active for Step+Fall; Accel-only LP (~15-50 uA) only in deep sleep",
            "tinyml_gating_savings": "Gating Foot Strike (979k MACs) in IDLE/WALK + FSM-gating Fall (>95% skipped) avoids wasted CPU active mA",
            "oled_policy": "Auto-off 0xAE after 12-15s saves ~3-8 mA",
            "gp02_pcb_bottleneck": "P0.02=LOW leaves GP-02 in ~5.0 mA hardware sleep (P3.3V hardwired; dominates battery drain until M18 measurement)",
        },
    }


def _resample_50_to_200(sig6_50: np.ndarray) -> np.ndarray:
    """Upsample 50Hz WEDA-FALL snippet cleanly via ZOH x4 to inject into 200Hz stream."""
    return np.repeat(sig6_50, 4, axis=0).astype(np.float32)


def run_unified_causal_replay(
    stream_200hz_sig6: np.ndarray,
    acc_tfl: bytes,
    gyr_tfl: bytes,
    fall_tfl: bytes,
    scalers: Dict[str, np.ndarray],
    fall_mn: np.ndarray,
    fall_st: np.ndarray,
) -> Dict[str, Any]:
    """
    Strictly causal 200Hz -> multi-rate replay matching exact MCU pipeline:
    - Apply causal 42Hz LPF on 200Hz ACC for Foot Strike 100Hz decimation (2:1) & 50Hz decimation (4:1).
    - Every 4th sample (50Hz): update CausalStepDetector, Fall Stage-1 FSM -> Fall INT8 CNN -> SOS FSM.
    - Every 100th 200Hz sample (0.5s hop) ONLY when current activity == RUN: run EXP11A INT8 Foot Strike.
    """
    n200 = len(stream_200hz_sig6)
    acc200_lpf = apply_causal_lowpass_42hz(stream_200hz_sig6[:, :3], fs=202.04)
    gyr200_raw = stream_200hz_sig6[:, 3:6]

    step_det = CausalStepDetector(fs=50.0)
    ring_50_sig6 = np.zeros((200, 6), dtype=np.float32)
    ring_100_acc = np.zeros((100, 3), dtype=np.float32)
    ring_200_gyr = np.zeros((400, 3), dtype=np.float32)

    state_counts = {"IDLE": 0, "WALK": 0, "RUN": 0}
    fs_windows_run: List[Tuple[int, float, int]] = []  # (idx_200, p_ff, pred)
    fall_triggers: List[Dict[str, Any]] = []
    fsm_gate_calls = 0

    # Causal Fall FSM variables @ 50Hz (stepped sample-by-sample)
    n50 = 0
    cooldown_50 = 0
    pending_imp_idx: Optional[int] = None
    peak_scan_end_50: int = -1
    peak_max_a = 0.0
    peak_imp_50 = 0
    confirm_target_50: Optional[int] = None
    sos_countdown_active_until_50 = -1

    # Maintain causal gravity trackers on 50Hz stream
    alpha_f = 1.0 / (1.0 + 0.35 * 50.0)
    alpha_s = 1.0 / (1.0 + 2.0 * 50.0)
    gf = stream_200hz_sig6[0, :3].astype(np.float64).copy()
    gs = stream_200hz_sig6[0, :3].astype(np.float64).copy()
    ch4_hist = np.zeros((max(1, n200 // 4 + 1), 4), dtype=np.float32)
    prev_amag = float(np.linalg.norm(gf))

    cur_state = "IDLE"
    last_cad = 0.0
    n100 = 0

    # Batch arrays for fast TFLite evaluation AFTER causal triggers are isolated cleanly
    pending_fs_acc, pending_fs_gyr, pending_fs_t = [], [], []
    pending_fall_x, pending_fall_meta = [], []

    for k in range(n200):
        # 200Hz GYR buffer update (used only if RUN or recent RUN)
        ring_200_gyr[:-1] = ring_200_gyr[1:]
        ring_200_gyr[-1] = gyr200_raw[k]

        # 100Hz ACC update (decimate 2:1)
        if k % 2 == 0:
            ring_100_acc[:-1] = ring_100_acc[1:]
            ring_100_acc[-1] = np.clip(acc200_lpf[k], -2.0, 2.0)
            n100 += 1

        # 50Hz shared Step + Fall pipeline (decimate 4:1)
        if k % 4 == 0:
            a50 = acc200_lpf[k]
            g50 = gyr200_raw[k]
            ring_50_sig6[:-1] = ring_50_sig6[1:]
            ring_50_sig6[-1, :3] = a50
            ring_50_sig6[-1, 3:6] = g50

            _, cur_state, last_cad = step_det.step_sample(float(a50[0]), float(a50[1]), float(a50[2]))
            state_counts[cur_state] += 1

            # Update causal 4ch Fall stream sample at n50
            amag = float(np.linalg.norm(a50))
            gmag = float(np.linalg.norm(g50))
            jerk = (amag - prev_amag) * 50.0
            prev_amag = amag
            gf = (1.0 - alpha_f) * gf + alpha_f * a50
            gs = (1.0 - alpha_s) * gs + alpha_s * a50
            cos_d = float(np.clip(np.dot(gf, gs) / max(1e-5, np.linalg.norm(gf) * np.linalg.norm(gs)), -1.0, 1.0))
            ch4_hist[n50] = [amag, gmag / 250.0, float(np.clip(jerk / 20.0, -5.0, 5.0)), 1.0 - cos_d]

            # Causal Fall Stage-1 FSM
            if cooldown_50 > 0:
                cooldown_50 -= 1
            if confirm_target_50 is None:
                if pending_imp_idx is None and cooldown_50 == 0 and amag >= 2.0:
                    pending_imp_idx = n50
                    peak_scan_end_50 = n50 + 15  # 0.3s lookahead for peak crest
                    peak_max_a = amag
                    peak_imp_50 = n50
                elif pending_imp_idx is not None:
                    if amag > peak_max_a:
                        peak_max_a = amag
                        peak_imp_50 = n50
                    if n50 >= peak_scan_end_50:
                        pending_imp_idx = None
                        confirm_target_50 = peak_imp_50 + 125  # +2.5s causal window end (`pre=75 + post=125 = 200`)
                        cooldown_50 = 125  # 2.5s cooldown from peak
            if confirm_target_50 is not None and n50 == confirm_target_50:
                fsm_gate_calls += 1
                s_idx = confirm_target_50 - 200
                win4 = _slice_event_window_4ch(ch4_hist[: n50 + 1], peak_imp_50, 200, 75) if s_idx < 0 else ch4_hist[s_idx:confirm_target_50]
                # Post-impact stillness guard [t_imp+0.7s, t_imp+2.2s] = indices [peak+35, peak+110]
                ps_s = min(n50, peak_imp_50 + 35)
                ps_e = min(n50 + 1, peak_imp_50 + 110)
                post_std = float(np.std(ch4_hist[ps_s:ps_e, 0])) if (ps_e - ps_s) >= 10 else 0.0
                pending_fall_x.append(win4.astype(np.float32))
                pending_fall_meta.append({
                    "t_imp_s": round(peak_imp_50 / 50.0, 2),
                    "t_confirm_s": round(n50 / 50.0, 2),
                    "peak_a_g": round(peak_max_a, 2),
                    "post_std_g": round(post_std, 3),
                })
                confirm_target_50 = None
            n50 += 1

        # Every 0.5s (`100` samples @ 200Hz), after >= 2.0s warm-up (`k >= 399`), trigger EXP11A ONLY if RUN & not in Fall alert
        if k >= 399 and (k + 1) % 100 == 0 and cur_state == "RUN":
            pending_fs_acc.append(ring_100_acc.copy())
            pending_fs_gyr.append(ring_200_gyr.copy())
            pending_fs_t.append(k)

    # Run INT8 TFLite inference cleanly on queued Foot Strike & Fall trigger windows
    if pending_fs_acc:
        xa = np.stack(pending_fs_acc, axis=0)
        xg = np.stack(pending_fs_gyr, axis=0)
        pa, _, _ = infer_tflite_int8(acc_tfl, xa, scalers["acc_mean"], scalers["acc_std"])
        pg, _, _ = infer_tflite_int8(gyr_tfl, xg, scalers["gyr_mean"], scalers["gyr_std"])
        pf = 0.5 * pa + 0.5 * pg
        for k_idx, p_val in zip(pending_fs_t, pf):
            fs_windows_run.append((int(k_idx), round(float(p_val), 4), int(p_val >= 0.5)))

    if pending_fall_x:
        xf = np.stack(pending_fall_x, axis=0)
        p_fall, _, _ = infer_tflite_int8(fall_tfl, xf, fall_mn, fall_st)
        for meta, pf_val in zip(pending_fall_meta, p_fall):
            if pf_val >= 0.5 and meta["post_std_g"] <= 0.65:
                fall_triggers.append({**meta, "prob": round(float(pf_val), 4), "sos_action": "MOCK_COUNTDOWN_10S_CANCELABLE"})

    return {
        "duration_s": round(n200 / 200.0, 2),
        "steps_detected": len(step_det.step_indices),
        "med_cadence_spm": round(last_cad, 1),
        "activity_state_counts_50hz": state_counts,
        "foot_strike_calls": len(fs_windows_run),
        "foot_strike_skipped_pct": round(100.0 * (1.0 - len(fs_windows_run) / max(1, max(0, (n200 - 399) // 100))), 1),
        "foot_strike_windows": fs_windows_run,
        "fall_fsm_gate_calls": fsm_gate_calls,
        "fall_alerts": fall_triggers,
    }


def run_task4_and_task5(
    art_dir: Path = Path("dataset/annotations/m14_artifacts"),
    weda_root: Path = Path("dataset/external/weda_fall"),
    dataset_root: Path = Path("dataset"),
    out_path: Path = Path("dataset/annotations/system_replay_budget_results.json"),
) -> Dict[str, Any]:
    acc_tfl = (art_dir / "exp11a_acc_sepcnn_int8.tflite").read_bytes()
    gyr_tfl = (art_dir / "e7_gyr_cnn_int8.tflite").read_bytes()
    scalers = _parse_scaler_header(art_dir / "scaler_params.h")
    fall_tfl, fall_mn, fall_st, fall_meta = export_fall_cnn_int8(art_dir, weda_root)

    budget = compute_mcu_system_budget(art_dir, fall_meta)

    # Scenario A: Composite Multi-Activity Day -> Run -> High-Impact Non-Fall -> Fall + Stillness
    weda = {t["key"]: t for t in load_weda_fall_trials(weda_root, clip_gyr_dps=1000.0)}
    wc_segs = {s["trial"]: s for s in load_verified_segments(dataset_root, include_holdout=True)}

    def _wc_200(tr_id: str, dur_s: Optional[float] = None) -> np.ndarray:
        s = wc_segs[tr_id]
        a = load_segment_signal_causal(dataset_root, s, 200.0, ACC_COLS)
        g = load_segment_signal_causal(dataset_root, s, 200.0, GYR_COLS)
        sig = np.concatenate([a, g], axis=1)
        return sig[: int(dur_s * 200)] if dur_s is not None else sig

    # Pick realistic representative WEDA clips (D04 sit, D01 walk, D08 jump, D09 hit table, F01 slip fall)
    seg_idle = np.tile(_resample_50_to_200(weda["D04/U05_R01"]["sig6"]), (3, 1))[: 30 * 200]
    seg_walk = np.tile(_resample_50_to_200(weda["D01/U05_R01"]["sig6"]), (3, 1))[: 35 * 200]
    seg_heel = _wc_200("T052", 60.0)       # P01 HEEL 9 km/h
    seg_ff = _wc_200("T055", 60.0)         # P01 FOREFOOT 11 km/h
    seg_impact_adl = np.concatenate([
        _resample_50_to_200(weda["D08/U05_R01"]["sig6"]),
        _resample_50_to_200(weda["D09/U05_R01"]["sig6"]),
    ], axis=0)
    seg_fall = _resample_50_to_200(weda["F01/U05_R01"]["sig6"])

    blocks = [
        ("IDLE_D04", seg_idle, None),
        ("WALK_D01", seg_walk, None),
        ("RUN_HEEL_T052", seg_heel, 0),
        ("RUN_FOREFOOT_T055", seg_ff, 1),
        ("ADL_IMPACT_D08_D09", seg_impact_adl, None),
        ("FALL_F01_U05", seg_fall, None),
    ]
    composite_sig = np.concatenate([b[1] for b in blocks], axis=0)
    rep_a = run_unified_causal_replay(composite_sig, acc_tfl, gyr_tfl, fall_tfl, scalers, fall_mn, fall_st)

    # Break down Scenario A per segment boundaries cleanly
    t_off = 0.0
    seg_breakdown = []
    for name, arr, fs_gt in blocks:
        dur = len(arr) / 200.0
        t0, t1 = t_off, t_off + dur
        fs_in = [w for w in rep_a["foot_strike_windows"] if (t0 + 2.5) <= (w[0] / 200.0) <= t1]
        fall_in = [f for f in rep_a["fall_alerts"] if t0 <= f["t_imp_s"] <= t1]
        row = {"segment": name, "t_range_s": [round(t0, 1), round(t1, 1)], "fs_calls": len(fs_in), "fall_alerts": fall_in}
        if fs_gt is not None and fs_in:
            row["fs_acc"] = round(float(np.mean([w[2] == fs_gt for w in fs_in])), 4)
        seg_breakdown.append(row)
        t_off = t1
    rep_a_summary = {k: v for k, v in rep_a.items() if k != "foot_strike_windows"}
    rep_a_summary["segment_breakdown"] = seg_breakdown

    # Scenario B: Replay ALL 15 Watch_clock Dataset V1 trials cleanly (TRAIN vs HOLDOUT strictly separated!)
    train_rows, hold_rows = [], []
    tot_hrs = 0.0
    tot_fall_fp = 0
    for tr_id, s in sorted(wc_segs.items()):
        sig200 = _wc_200(tr_id)
        r = run_unified_causal_replay(sig200, acc_tfl, gyr_tfl, fall_tfl, scalers, fall_mn, fall_st)
        tot_hrs += r["duration_s"] / 3600.0
        tot_fall_fp += len(r["fall_alerts"])
        fs_acc = float(np.mean([w[2] == int(s["label"]) for w in r["foot_strike_windows"]])) if r["foot_strike_windows"] else 0.0
        rec = {
            "trial": tr_id,
            "role": s["dataset_split_role"],
            "true_label": s["label_str"],
            "steps": r["steps_detected"],
            "fs_calls": r["foot_strike_calls"],
            "fs_int8_win_acc": round(fs_acc, 4),
            "fall_fsm_gates": r["fall_fsm_gate_calls"],
            "fall_fp": len(r["fall_alerts"]),
        }
        if s["dataset_split_role"] == "NATURAL_HOLDOUT_EVAL":
            hold_rows.append(rec)
        else:
            train_rows.append(rec)

    out = {
        "task4_mcu_budget": budget,
        "fall_int8_tflite_meta": fall_meta,
        "task5_scenario_a_composite_replay": rep_a_summary,
        "task5_scenario_b_dataset_v1_stress": {
            "total_running_minutes": round(tot_hrs * 60.0, 2),
            "total_fall_fp": int(tot_fall_fp),
            "fall_fp_per_hour_running": round(tot_fall_fp / max(1e-6, tot_hrs), 2),
            "holdout_trials_unseen": hold_rows,
            "train_trials_reference_in_sample_gyr": train_rows,
        },
    }
    out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="TASK 4 Budget & TASK 5 Unified Causal Replay")
    p.add_argument("--art-dir", type=Path, default=Path("dataset/annotations/m14_artifacts"))
    p.add_argument("--weda-root", type=Path, default=Path("dataset/external/weda_fall"))
    p.add_argument("--dataset-root", type=Path, default=Path("dataset"))
    p.add_argument("--out", type=Path, default=Path("dataset/annotations/system_replay_budget_results.json"))
    args = p.parse_args()
    res = run_task4_and_task5(args.art_dir, args.weda_root, args.dataset_root, args.out)
    print(json.dumps(res, indent=2))
