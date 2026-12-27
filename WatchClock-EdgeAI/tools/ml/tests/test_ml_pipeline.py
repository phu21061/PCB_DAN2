from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
import torch

from tools.ml.ablation import apply_causal_highpass_05hz, transform_window_group_rms
from tools.ml.final_eval import apply_causal_lowpass_42hz, apply_temporal_strategy
from tools.ml.fusion_domain import align_predictions_by_end_time, compute_complementarity, slice_windows_with_end_times
from tools.ml.dataset_v1 import (
    ACC_COLS,
    ALL_6_COLS,
    LOSO_FOLDS,
    build_loso_fold_windows,
    load_verified_segments,
    slice_windows,
)
from tools.ml.external_strikewatch import load_strikewatch_segments
from tools.ml.features import extract_tabular_features, get_tabular_feature_names
from tools.ml.models import (
    TinyML1DCNN,
    TinyML1DSepCNN,
    count_model_params,
    estimate_cnn_macs,
    estimate_sepcnn_macs,
)


def test_slice_windows_and_no_overlap_leakage():
    sig = np.random.randn(600, 6).astype(np.float32)  # 3.0s @ 200 Hz
    X1, y1 = slice_windows(sig, label=0, window_s=1.0, hz=200.0, overlap=0.5)
    assert X1.shape == (5, 200, 6)
    assert np.all(y1 == 0)

    X2, y2 = slice_windows(sig, label=1, window_s=2.0, hz=200.0, overlap=0.5)
    assert X2.shape == (2, 400, 6)
    assert np.all(y2 == 1)


def test_tabular_features_and_tinyml_1d_cnn_shapes():
    X3 = np.random.randn(8, 200, 3).astype(np.float32)
    f3 = extract_tabular_features(X3, fs=200.0, channels=ACC_COLS)
    # 3 axes + 1 |a| mag = 4 channels * 14 features = 56
    assert f3.shape == (8, 56)

    X6 = np.random.randn(8, 200, 6).astype(np.float32)
    f6 = extract_tabular_features(X6, fs=200.0, channels=ALL_6_COLS)
    # 6 axes + |a| + |w| = 8 channels * 14 features = 112
    assert f6.shape == (8, 112)

    net = TinyML1DCNN(in_channels=6, num_classes=2)
    logits = net(torch.from_numpy(np.transpose(X6, (0, 2, 1))))
    assert logits.shape == (8, 2)
    assert len(get_tabular_feature_names(ALL_6_COLS)) == 112
    assert count_model_params(net) > 5000
    assert estimate_cnn_macs(6, 200, 2) > 0

    sep = TinyML1DSepCNN(in_channels=3, num_classes=2)
    logits_sep = sep(torch.from_numpy(np.transpose(X3[:, :100, :], (0, 2, 1))))
    assert logits_sep.shape == (8, 2)
    assert count_model_params(sep) < count_model_params(TinyML1DCNN(in_channels=3, num_classes=2))
    assert estimate_sepcnn_macs(3, 100, 2) < estimate_cnn_macs(3, 100, 2)


def test_strikewatch_adapter_units_and_labels():
    sw_root = Path("dataset/external/strikewatch")
    if not (sw_root / "data" / "csv").exists():
        pytest.skip("StrikeWatch external dataset not downloaded")
    segs = load_strikewatch_segments(sw_root)
    assert len(segs) == 24
    assert {s["participant"] for s in segs} == {f"SW_P{i:02d}" for i in range(1, 13)}
    for s in segs:
        assert s["signal_100hz"].shape[1] == 3
        assert np.all(np.abs(s["signal_100hz"]) <= 2.01)  # m/s^2 converted cleanly to +-2g
        if "HEEL" in s["trial"]:
            assert s["label"] == 0 and s["label_str"] == "HEEL"
        else:
            assert s["label"] == 1 and s["label_str"] == "FOREFOOT"


def test_dataset_v1_loso_zero_leakage():
    dataset_root = Path("dataset")
    if not (dataset_root / "annotations" / "ground_truth_annotations.csv").exists():
        pytest.skip("Dataset V1 annotations not present")

    segs = load_verified_segments(dataset_root, include_holdout=False)
    assert len(segs) == 12
    trials = {s["trial"] for s in segs}
    assert trials.isdisjoint({"T051", "T056", "T062", "T050", "T057", "T064", "T066"})

    fold_name, tr_subjs, te_subj = LOSO_FOLDS[0]
    assert te_subj == "P01"

    fold_100 = build_loso_fold_windows(dataset_root, segs, tr_subjs, te_subj, 100.0, 1.0, ALL_6_COLS)
    assert fold_100["X_train"].shape[1:] == (100, 6)
    assert fold_100["X_test"].shape[1:] == (100, 6)
    assert {m[1] for m in fold_100["train_meta"]} == {"P02", "P03"}
    assert {m[1] for m in fold_100["test_meta"]} == {"P01"}
    assert np.all(np.isfinite(fold_100["X_train"]))
    assert np.all(np.isfinite(fold_100["X_test"]))
    assert np.allclose(fold_100["X_train"].mean(axis=(0, 1)), 0.0, atol=1e-4)

    fold_200 = build_loso_fold_windows(dataset_root, segs, tr_subjs, te_subj, 200.0, 1.0, ALL_6_COLS)
    assert fold_200["X_train"].shape[1:] == (200, 6)
    assert fold_200["X_test"].shape[1:] == (200, 6)
    assert {m[0] for m in fold_200["test_meta"]} == {"T052", "T053", "T054", "T055"}
    assert {m[3] for m in fold_200["test_meta"]} == {9.0, 11.0}


def test_causal_highpass_and_group_rms_guards():
    # 1. Causal HPF: prefix must not depend on future tail samples + removes DC step
    rng = np.random.default_rng(7)
    sig_a = np.ones((400, 6), dtype=np.float32) * 2.5 + 0.1 * rng.standard_normal((400, 6)).astype(np.float32)
    sig_b = sig_a.copy()
    sig_b[200:, :] += 50.0
    out_a = apply_causal_highpass_05hz(sig_a, fs=200.0)
    out_b = apply_causal_highpass_05hz(sig_b, fs=200.0)
    assert np.allclose(out_a[:200], out_b[:200], atol=1e-6)
    assert abs(float(out_a[-100:, 0].mean())) < 0.15

    # 2. Group RMS guard: zeros & micro-noise stay finite without divide-by-zero or noise blow-up
    zeros = np.zeros((2, 200, 6), dtype=np.float32)
    micro = np.full((1, 200, 6), 1e-4, dtype=np.float32)
    out_z = transform_window_group_rms(zeros, zero_mean=True)
    out_m = transform_window_group_rms(micro, zero_mean=False)
    assert np.all(np.isfinite(out_z)) and np.all(out_z == 0.0)
    assert np.all(np.isfinite(out_m)) and np.max(np.abs(out_m)) < 0.01


def test_causal_end_time_alignment_and_complementarity():
    # ACC 100Hz 1s step 0.5s vs GYR 200Hz 2s step 1.0s starting at same imu_start_s=10.0s
    acc_sig = np.zeros((400, 3), dtype=np.float32)  # 4.0s
    gyr_sig = np.zeros((800, 3), dtype=np.float32)  # 4.0s
    _, ya, ta = slice_windows_with_end_times(acc_sig, 0, 1.0, 100.0, 0.5, t_offset_s=10.0)
    _, yg, tg = slice_windows_with_end_times(gyr_sig, 0, 2.0, 200.0, 0.5, t_offset_s=10.0)
    assert list(ta) == [11.0, 11.5, 12.0, 12.5, 13.0, 13.5, 14.0]
    assert list(tg) == [12.0, 13.0, 14.0]
    pa, pg, y_al, _, _, e_al = align_predictions_by_end_time(
        np.array(["T01"] * len(ta)), ta, np.arange(len(ta)) * 0.1,
        np.array(["T01"] * len(tg)), tg, np.array([0.8, 0.2, 0.7]),
        yg, np.array(["P1"] * len(tg)),
    )
    assert list(e_al) == [12.0, 13.0, 14.0]
    assert np.allclose(pa, [0.2, 0.4, 0.6])
    c = compute_complementarity(np.array([0, 0, 1, 1]), np.array([0.1, 0.9, 0.9, 0.1]), np.array([0.1, 0.1, 0.1, 0.9]))
    assert c["both_right"] == 0.25 and c["acc_right_gyr_wrong"] == 0.25 and c["acc_wrong_gyr_right"] == 0.5 and c["oracle_upper_acc"] == 1.0


def test_causal_lowpass_and_temporal_boundary_reset():
    # 1. forward_features shape on both CNN & SepCNN
    x_t = torch.randn(4, 3, 100)
    assert TinyML1DCNN(3, 2).forward_features(x_t).shape == (4, 32)
    assert TinyML1DSepCNN(3, 2).forward_features(x_t).shape == (4, 32)

    # 2. Causal 42 Hz lowpass: future samples cannot change prefix
    rng = np.random.default_rng(11)
    s1 = rng.standard_normal((300, 3)).astype(np.float32)
    s2 = s1.copy()
    s2[150:] += 100.0
    assert np.allclose(apply_causal_lowpass_42hz(s1)[:150], apply_causal_lowpass_42hz(s2)[:150], atol=1e-6)

    # 3. Temporal decision resets at trial boundaries & emits UNKNOWN cleanly
    probs = np.array([0.9, 0.9, 0.9, 0.1, 0.52])
    trials = np.array(["T1", "T1", "T1", "T2", "T2"])
    ends = np.array([1.0, 2.0, 3.0, 1.0, 2.0])
    p_maj, _ = apply_temporal_strategy(probs, trials, ends, "MAJ_3")
    assert p_maj[3] == 0  # T2 sample 0 must NOT be polluted by T1's [0.9, 0.9, 0.9]
    p_unk, acc = apply_temporal_strategy(probs, trials, ends, "UNK_RAW_015")
    assert p_unk[4] == -1 and bool(acc[4]) is False


def test_full_int8_tflite_export_and_causal_fall_step_modules():
    from tools.ml.export_int8 import build_keras_equivalent, convert_to_full_int8_tflite, infer_tflite_int8
    from tools.ml.fall_weda import extract_invariant_4ch, run_fsm_stage1_and_dsp
    from tools.ml.step_clemson import CausalStepDetector

    # 1. Keras + Full-Integer INT8 TFLite conversion parity for TinyML1DSepCNN
    rng = np.random.default_rng(99)
    X_raw = rng.standard_normal((24, 100, 3)).astype(np.float32)
    mn = X_raw.mean(axis=(0, 1), keepdims=True)
    st = np.maximum(1e-5, X_raw.std(axis=(0, 1), keepdims=True))
    pt_sep = TinyML1DSepCNN(in_channels=3, num_classes=2).eval()
    with torch.no_grad():
        p_pt = torch.softmax(pt_sep(torch.from_numpy(np.transpose((X_raw - mn) / st, (0, 2, 1)))), dim=1)[:, 1].numpy()
    k_sep = build_keras_equivalent(pt_sep, 100, 3, include_softmax=True)
    p_kr = k_sep.predict(((X_raw - mn) / st)[:, None, :, :], verbose=0)[:, 1]
    assert float(np.max(np.abs(p_pt - p_kr))) < 1e-5

    tfl_bytes, tfl_meta = convert_to_full_int8_tflite(k_sep, X_raw, mn, st, max_rep_samples=24, seed=42)
    assert tfl_meta["all_ops_int8_compatible"] is True
    assert tfl_meta["input_dtype"] == "int8" and tfl_meta["output_dtype"] == "int8"
    p_q, q_in, q_out = infer_tflite_int8(tfl_bytes, X_raw[:4], mn, st)
    assert q_in.shape == (4, 100, 3) and q_out.shape == (4, 2) and np.all(np.isfinite(p_q))

    # 2. Fall 4ch causal invariance + FSM impact+tilt+stillness vs continuous oscillation
    sig_fall = np.zeros((500, 6), dtype=np.float32)
    sig_fall[:, 2] = 1.0  # upright Z=1g
    sig_fall[200:204, 2] = 3.2  # impact burst at t=4.0s
    sig_fall[205:, 2] = 0.0
    sig_fall[205:, 0] = 1.0  # horizontal X=1g (90 deg tilt) + stillness
    sig_fall_future = sig_fall.copy()
    sig_fall_future[350:, :] += 5.0
    assert np.allclose(extract_invariant_4ch(sig_fall)[:300], extract_invariant_4ch(sig_fall_future)[:300], atol=1e-6)
    tg = np.arange(500, dtype=np.float64) * 0.02
    cands, alerts = run_fsm_stage1_and_dsp(tg, sig_fall, fs=50.0)
    assert len(cands) == 1 and len(alerts) == 1 and alerts[0]["deg_change"] > 60.0

    # 3. Step detector: counts steady walking pulses and stays 0 during stationary tremor
    det = CausalStepDetector(fs=50.0)
    t50 = np.arange(500) / 50.0  # 10s @ 100 SPM (1.667 Hz) -> ~16-17 steps
    walk_z = 1.0 + 0.35 * np.sin(2.0 * np.pi * (100.0 / 60.0) * t50)
    for vz in walk_z:
        steps_w, st_w, _ = det.step_sample(0.0, 0.0, float(vz))
    assert 14 <= steps_w <= 18
    det.reset()
    for vz in 1.0 + 0.03 * np.sin(2.0 * np.pi * 2.0 * t50):
        steps_i, st_i, _ = det.step_sample(0.0, 0.0, float(vz))
    assert steps_i == 0 and st_i == "IDLE"


def test_causal_lowpass_18hz_antialias_and_header_parity():
    from tools.ml.step_clemson import apply_causal_lowpass_18hz

    rng = np.random.default_rng(19)
    fs = 202.04
    t = np.arange(800, dtype=np.float64) / fs
    s1 = (0.5 + np.sin(2.0 * np.pi * 50.0 * t))[:, None].astype(np.float32) + 0.01 * rng.standard_normal((800, 1)).astype(np.float32)
    s2 = s1.copy()
    s2[300:] += 100.0
    assert np.allclose(apply_causal_lowpass_18hz(s1, fs=fs)[:300], apply_causal_lowpass_18hz(s2, fs=fs)[:300], atol=1e-6)
    y1 = apply_causal_lowpass_18hz(s1, fs=fs)
    assert abs(float(y1[400:, 0].mean()) - 0.5) < 0.05
    assert float(y1[400:, 0].std()) < 0.03  # >30 dB suppression of 50 Hz aliasing component

    hdr = Path("firmware/bringup/include/ml/scaler_params.h")
    if hdr.exists():
        txt = hdr.read_text(encoding="utf-8")
        assert "CAUSAL_LPF_42HZ_ZI" in txt and "CAUSAL_LPF_18HZ_SOS" in txt and "CAUSAL_LPF_18HZ_ZI" in txt

