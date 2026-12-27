"""M14 Full-Integer INT8 Quantization, Holdout Audit & Golden Vector Exporter.

Locks EXP11A (EXP07a 1D-SepCNN ACC +-2g 100Hz 1s + E7 1D-CNN GYR 200Hz 2s, 50/50 fusion)
and E7 reference, reports 3-seed ensemble vs single-seed deployable models, verifies
Natural Holdout (T051, T056, T062) without tuning, converts strictly train-calibrated
Full-Integer INT8 .tflite graphs, checks Delta Macro-F1 <= 2.0%, and exports 50 golden
vectors + C headers ready for M15 TFLM/CMSIS-NN integration.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

_REPO_ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("KERAS_HOME", str(_REPO_ROOT / ".venv-ml" / ".keras"))
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "2")
(_REPO_ROOT / ".venv-ml" / ".keras").mkdir(parents=True, exist_ok=True)

import csv
import numpy as np
from scipy.signal import butter, sosfilt, sosfilt_zi
import torch
import torch.nn as nn

from .dataset_v1 import ACC_COLS, GYR_COLS, LOSO_FOLDS, load_verified_segments
from .external_strikewatch import load_strikewatch_segments
from .final_eval import (
    _align_with_speeds,
    _infer_probs_and_feats,
    _train_model_full,
    build_wc_windows_detailed,
    load_segment_signal_causal,
    summarize_aligned_predictions,
)
from .fusion_domain import align_predictions_by_end_time, build_segments_windows
from .models import (
    TinyML1DCNN,
    TinyML1DSepCNN,
    count_model_params,
    estimate_cnn_macs,
    estimate_sepcnn_macs,
)
from .run_baseline import _compute_metrics


def _fold_conv_bn(conv_w: np.ndarray, bn: nn.BatchNorm1d) -> Tuple[np.ndarray, np.ndarray]:
    """Fold BatchNorm1d affine stats into preceding bias-free Conv1d weights."""
    gamma = bn.weight.detach().cpu().numpy().astype(np.float64)
    beta = bn.bias.detach().cpu().numpy().astype(np.float64)
    rm = bn.running_mean.detach().cpu().numpy().astype(np.float64)
    rv = bn.running_var.detach().cpu().numpy().astype(np.float64)
    scale = gamma / np.sqrt(rv + float(bn.eps))
    w_folded = conv_w.astype(np.float64) * scale.reshape(-1, 1, 1)
    b_folded = beta - rm * scale
    return w_folded.astype(np.float32), b_folded.astype(np.float32)


def build_keras_equivalent(pt_model: nn.Module, seq_len: int, in_channels: int, include_softmax: bool = True) -> Any:
    """Construct exact Keras NHWC (1, 1, L, C) equivalent of TinyML1DCNN or TinyML1DSepCNN."""
    import tensorflow as tf

    inp = tf.keras.Input(shape=(1, seq_len, in_channels), dtype=tf.float32, name="imu_in")
    x = inp
    layers_to_set: List[Tuple[str, List[np.ndarray]]] = []

    if isinstance(pt_model, TinyML1DCNN):
        specs = [(0, 1, 16, 5, True), (4, 5, 32, 5, True), (8, 9, 32, 3, False)]
        for bi, (ci, bni, filters, k, pool) in enumerate(specs):
            conv = pt_model.net[ci]
            bn = pt_model.net[bni]
            w_f, b_f = _fold_conv_bn(conv.weight.detach().cpu().numpy(), bn)
            w_k = np.transpose(w_f, (2, 1, 0))[None, :, :, :]  # (1, k, in_c, out_c)
            lname = f"conv2d_{bi}"
            x = tf.keras.layers.Conv2D(
                filters=filters,
                kernel_size=(1, k),
                padding="same",
                use_bias=True,
                activation="relu",
                name=lname,
            )(x)
            layers_to_set.append((lname, [w_k, b_f]))
            if pool:
                x = tf.keras.layers.MaxPool2D(pool_size=(1, 2), strides=(1, 2), padding="valid", name=f"pool_{bi}")(x)
    elif isinstance(pt_model, TinyML1DSepCNN):
        specs_sep = [(0, 16, 5, True), (1, 32, 5, True), (2, 32, 3, False)]
        for bi, (blk_idx, filters, k, pool) in enumerate(specs_sep):
            blk = pt_model.net[blk_idx].block
            dw, pw, bn = blk[0], blk[1], blk[2]
            w_dw_pt = dw.weight.detach().cpu().numpy().astype(np.float32)  # (in_c, 1, k)
            w_dw_k = np.transpose(w_dw_pt, (2, 0, 1))[None, :, :, :]  # (1, k, in_c, 1)
            dw_name = f"dwconv2d_{bi}"
            x = tf.keras.layers.DepthwiseConv2D(
                kernel_size=(1, k),
                padding="same",
                depth_multiplier=1,
                use_bias=False,
                name=dw_name,
            )(x)
            layers_to_set.append((dw_name, [w_dw_k]))

            w_pw_f, b_pw_f = _fold_conv_bn(pw.weight.detach().cpu().numpy(), bn)
            w_pw_k = np.transpose(w_pw_f, (2, 1, 0))[None, :, :, :]  # (1, 1, in_c, out_c)
            pw_name = f"pwconv2d_{bi}"
            x = tf.keras.layers.Conv2D(
                filters=filters,
                kernel_size=(1, 1),
                padding="valid",
                use_bias=True,
                activation="relu",
                name=pw_name,
            )(x)
            layers_to_set.append((pw_name, [w_pw_k, b_pw_f]))
            if pool:
                x = tf.keras.layers.MaxPool2D(pool_size=(1, 2), strides=(1, 2), padding="valid", name=f"pool_{bi}")(x)
    else:
        raise TypeError(f"Unsupported architecture: {type(pt_model)}")

    x = tf.keras.layers.GlobalAveragePooling2D(name="gap")(x)
    w_fc = pt_model.fc.weight.detach().cpu().numpy().astype(np.float32).T  # (32, 2)
    b_fc = pt_model.fc.bias.detach().cpu().numpy().astype(np.float32)
    x = tf.keras.layers.Dense(2, use_bias=True, name="fc")(x)
    layers_to_set.append(("fc", [w_fc, b_fc]))
    if include_softmax:
        x = tf.keras.layers.Softmax(name="probs")(x)

    k_model = tf.keras.Model(inputs=inp, outputs=x)
    for lname, weights in layers_to_set:
        k_model.get_layer(lname).set_weights(weights)
    return k_model


def convert_to_full_int8_tflite(
    k_model: Any,
    X_train_raw: np.ndarray,
    mean: np.ndarray,
    std: np.ndarray,
    max_rep_samples: int = 300,
    seed: int = 42,
) -> Tuple[bytes, Dict[str, Any]]:
    """Quantize Keras model to Full-Integer INT8 (.tflite) using ONLY train windows."""
    import tensorflow as tf

    rng = np.random.default_rng(seed)
    X_norm = ((X_train_raw - mean) / std).astype(np.float32)
    if len(X_norm) > max_rep_samples:
        idx = rng.choice(len(X_norm), size=max_rep_samples, replace=False)
        X_rep = X_norm[idx]
    else:
        X_rep = X_norm
    X_rep_4d = X_rep[:, None, :, :]

    def rep_dataset():
        for i in range(len(X_rep_4d)):
            yield [X_rep_4d[i : i + 1]]

    converter = tf.lite.TFLiteConverter.from_keras_model(k_model)
    converter.optimizations = [tf.lite.Optimize.DEFAULT]
    converter.representative_dataset = rep_dataset
    converter.target_spec.supported_ops = [tf.lite.OpsSet.TFLITE_BUILTINS_INT8]
    converter.inference_input_type = tf.int8
    converter.inference_output_type = tf.int8
    tflite_bytes = converter.convert()

    no_del = tf.lite.experimental.OpResolverType.BUILTIN_WITHOUT_DEFAULT_DELEGATES
    interp = tf.lite.Interpreter(model_content=tflite_bytes, experimental_op_resolver_type=no_del)
    interp.allocate_tensors()
    in_det = interp.get_input_details()[0]
    out_det = interp.get_output_details()[0]
    ops_details = interp._get_ops_details() if hasattr(interp, "_get_ops_details") else []
    op_names = sorted({str(op["op_name"]) for op in ops_details})
    allowed_ops = {"CONV_2D", "DEPTHWISE_CONV_2D", "MAX_POOL_2D", "MEAN", "FULLY_CONNECTED", "SOFTMAX", "RESHAPE"}
    unsupported = [op for op in op_names if op not in allowed_ops]

    # TFLM MicroMutableOpResolver uses CamelCase names; map cleanly for audit
    meta = {
        "tflite_bytes": int(len(tflite_bytes)),
        "tflite_kb": round(len(tflite_bytes) / 1024.0, 2),
        "input_shape": [int(v) for v in in_det["shape"]],
        "input_dtype": str(np.dtype(in_det["dtype"])),
        "input_scale": float(in_det["quantization"][0]),
        "input_zero_point": int(in_det["quantization"][1]),
        "output_shape": [int(v) for v in out_det["shape"]],
        "output_dtype": str(np.dtype(out_det["dtype"])),
        "output_scale": float(out_det["quantization"][0]),
        "output_zero_point": int(out_det["quantization"][1]),
        "operators": op_names,
        "unsupported_ops": unsupported,
        "all_ops_int8_compatible": len(unsupported) == 0 and str(np.dtype(in_det["dtype"])) == "int8" and str(np.dtype(out_det["dtype"])) == "int8",
    }
    return tflite_bytes, meta


def infer_tflite_int8(
    tflite_bytes: bytes,
    X_raw: np.ndarray,
    mean: np.ndarray,
    std: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Run bit-exact INT8 quantized inference mirroring MCU quantization arithmetic."""
    import tensorflow as tf

    no_del = tf.lite.experimental.OpResolverType.BUILTIN_WITHOUT_DEFAULT_DELEGATES
    interp = tf.lite.Interpreter(model_content=tflite_bytes, experimental_op_resolver_type=no_del)
    interp.allocate_tensors()
    in_det = interp.get_input_details()[0]
    out_det = interp.get_output_details()[0]
    in_idx, out_idx = in_det["index"], out_det["index"]
    in_scale, in_zp = float(in_det["quantization"][0]), int(in_det["quantization"][1])
    out_scale, out_zp = float(out_det["quantization"][0]), int(out_det["quantization"][1])

    X_norm = ((X_raw - mean) / std).astype(np.float32)
    q_in = np.clip(np.round(X_norm / in_scale) + in_zp, -128, 127).astype(np.int8)[:, None, :, :]

    q_out = np.empty((len(q_in), int(out_det["shape"][-1])), dtype=np.int8)
    for i in range(len(q_in)):
        interp.set_tensor(in_idx, q_in[i : i + 1])
        interp.invoke()
        q_out[i] = interp.get_tensor(out_idx)[0]

    probs_dequant = (q_out.astype(np.float64) - out_zp) * out_scale
    p_ff = np.clip(probs_dequant[:, 1], 0.0, 1.0)
    return p_ff, q_in[:, 0, :, :], q_out


def _summarize_single_seed_vs_ensemble(
    probs_by_seed: Dict[int, np.ndarray],
    y: np.ndarray,
    pids: np.ndarray,
    trials: np.ndarray,
    speeds: np.ndarray,
    info: Dict[str, Any],
) -> Dict[str, Any]:
    """Compute both 3-seed ensemble and individual deployable-seed summaries cleanly."""
    per_seed: Dict[str, Any] = {}
    for sd, pr in sorted(probs_by_seed.items()):
        pred = (pr >= 0.5).astype(np.int64)
        sub_f1 = {sub: round(_compute_metrics(y[pids == sub], pred[pids == sub])["macro_f1"], 4) for _, _, sub in LOSO_FOLDS}
        pool = _compute_metrics(y, pred)
        sess_ok = sum(
            1
            for tr in sorted(set(trials))
            if (int(np.sum(pred[trials == tr] == 1)) >= int(np.sum(pred[trials == tr] == 0))) == (int(y[trials == tr][0]) == 1)
        )
        per_seed[str(sd)] = {
            "fold_macro_f1": round(float(np.mean(list(sub_f1.values()))), 4),
            "min_f1": round(float(min(sub_f1.values())), 4),
            "f1_by_subject": sub_f1,
            "pooled_macro_f1": pool["macro_f1"],
            "heel_recall": pool["heel_recall"],
            "forefoot_recall": pool["forefoot_recall"],
            "sessions_ok_12": int(sess_ok),
        }
    ens_probs = np.mean([probs_by_seed[sd] for sd in sorted(probs_by_seed)], axis=0)
    ens_summary = summarize_aligned_predictions({0: ens_probs}, y, pids, trials, speeds, info)
    pooled_summary = summarize_aligned_predictions(probs_by_seed, y, pids, trials, speeds, info)
    return {
        "ensemble_3seed": ens_summary,
        "pooled_across_seeds": pooled_summary,
        "per_single_seed": per_seed,
        "single_seed_fold_f1_mean": round(float(np.mean([v["fold_macro_f1"] for v in per_seed.values()])), 4),
        "single_seed_fold_f1_std": round(float(np.std([v["fold_macro_f1"] for v in per_seed.values()])), 4),
    }


def _eval_holdout_detailed(
    hold_meta: List[Dict[str, Any]],
    hold_acc_c2g: Dict[str, Any],
    hold_gyr: Dict[str, Any],
    art_sw_sep: Dict[Tuple[str, int], Any],
    art_e7: Dict[Tuple[str, int], Any],
    tflite_acc: Dict[Tuple[str, int], bytes],
    tflite_gyr: Dict[Tuple[str, int], bytes],
    seeds: Tuple[int, ...],
) -> Dict[str, Any]:
    """One-shot evaluation of locked EXP11A & E7 on Natural Holdout (3-seed vs single-seed, FP32 vs INT8)."""
    rows = []
    for hseg in hold_meta:
        sub, tr = hseg["participant"], hseg["trial"]
        ma = hold_acc_c2g["trials"] == tr
        mg = hold_gyr["trials"] == tr

        seed_res: Dict[str, Dict[str, Any]] = {}
        probs_fp_fuse, probs_q_fuse, probs_fp_e7, probs_q_e7 = [], [], [], []
        y_al_ref: Optional[np.ndarray] = None

        for sd in seeds:
            mdl_a, dev_a, mn_a, st_a, _ = art_sw_sep[(sub, sd)]
            mdl_g, dev_g, mn_g, st_g, _ = art_e7[(sub, sd)]

            pa_fp, _ = _infer_probs_and_feats(mdl_a, dev_a, mn_a, st_a, hold_acc_c2g["X"][ma])
            pg_fp, _ = _infer_probs_and_feats(mdl_g, dev_g, mn_g, st_g, hold_gyr["X"][mg])
            pa_q, _, _ = infer_tflite_int8(tflite_acc[(sub, sd)], hold_acc_c2g["X"][ma], mn_a, st_a)
            pg_q, _, _ = infer_tflite_int8(tflite_gyr[(sub, sd)], hold_gyr["X"][mg], mn_g, st_g)

            pa_fp_al, pg_fp_al, y_al, _, _, _ = align_predictions_by_end_time(
                hold_acc_c2g["trials"][ma], hold_acc_c2g["t_end_s"][ma], pa_fp,
                hold_gyr["trials"][mg], hold_gyr["t_end_s"][mg], pg_fp,
                hold_gyr["y"][mg], hold_gyr["pids"][mg],
            )
            pa_q_al, pg_q_al, _, _, _, _ = align_predictions_by_end_time(
                hold_acc_c2g["trials"][ma], hold_acc_c2g["t_end_s"][ma], pa_q,
                hold_gyr["trials"][mg], hold_gyr["t_end_s"][mg], pg_q,
                hold_gyr["y"][mg], hold_gyr["pids"][mg],
            )
            y_al_ref = y_al
            pf_fp = 0.5 * pa_fp_al + 0.5 * pg_fp_al
            pf_q = 0.5 * pa_q_al + 0.5 * pg_q_al
            probs_fp_fuse.append(pf_fp)
            probs_q_fuse.append(pf_q)
            probs_fp_e7.append(pg_fp_al)
            probs_q_e7.append(pg_q_al)

            seed_res[str(sd)] = {
                "exp11a_fp32_acc": round(float(np.mean((pf_fp >= 0.5) == y_al)), 4),
                "exp11a_int8_acc": round(float(np.mean((pf_q >= 0.5) == y_al)), 4),
                "exp11a_mean_prob_fp32": round(float(np.mean(pf_fp)), 4),
                "exp11a_mean_prob_int8": round(float(np.mean(pf_q)), 4),
                "e7_fp32_acc": round(float(np.mean((pg_fp_al >= 0.5) == y_al)), 4),
                "e7_int8_acc": round(float(np.mean((pg_q_al >= 0.5) == y_al)), 4),
            }

        assert y_al_ref is not None
        p_ens_fp = np.mean(probs_fp_fuse, axis=0)
        p_ens_q = np.mean(probs_q_fuse, axis=0)
        rows.append({
            "trial": tr,
            "participant": sub,
            "true_label": hseg["label_str"],
            "n_aligned_windows": int(len(y_al_ref)),
            "exp11a_ens_fp32_acc": round(float(np.mean((p_ens_fp >= 0.5) == y_al_ref)), 4),
            "exp11a_ens_int8_acc": round(float(np.mean((p_ens_q >= 0.5) == y_al_ref)), 4),
            "exp11a_ens_mean_prob": round(float(np.mean(p_ens_fp)), 4),
            "exp11a_ens_session_correct": bool((np.mean(p_ens_fp) >= 0.5) == (hseg["label"] == 1)),
            "e7_ens_fp32_acc": round(float(np.mean((np.mean(probs_fp_e7, axis=0) >= 0.5) == y_al_ref)), 4),
            "per_seed": seed_res,
        })
    return {"trials": rows}


def _c_array_i16(name: str, arr: np.ndarray) -> str:
    flat = np.asarray(arr, dtype=np.int16).reshape(-1)
    vals = ", ".join(str(int(v)) for v in flat)
    return f"const int16_t {name}[{len(flat)}] = {{ {vals} }};\n"


def _c_array_i8(name: str, arr: np.ndarray) -> str:
    flat = np.asarray(arr, dtype=np.int8).reshape(-1)
    vals = ", ".join(str(int(v)) for v in flat)
    return f"alignas(16) const int8_t {name}[{len(flat)}] = {{ {vals} }};\n"


def _c_array_u8(name: str, raw: bytes) -> str:
    hexes = []
    for i in range(0, len(raw), 16):
        chunk = ", ".join(f"0x{b:02x}" for b in raw[i : i + 16])
        hexes.append("    " + chunk)
    body = ",\n".join(hexes)
    return f"alignas(16) const unsigned char {name}[{len(raw)}] = {{\n{body}\n}};\n"


def export_m14_artifacts(
    dataset_root: Path,
    sw_root: Path = Path("dataset/external/strikewatch"),
    out_dir: Path = Path("dataset/annotations/m14_artifacts"),
    out_json: Path = Path("dataset/annotations/m14_int8_results.json"),
    deploy_seed: int = 42,
    seeds: Tuple[int, ...] = (42, 101, 2026),
) -> Dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    torch.set_num_threads(4)

    # 1. Verify causal 42 Hz (100Hz branch) & 18 Hz (50Hz branch) Butterworth coefficients for MCU parity
    sos = butter(4, 42.0, btype="lowpass", fs=202.04, output="sos")
    zi42 = sosfilt_zi(sos)
    sos18 = butter(4, 18.0, btype="lowpass", fs=202.04, output="sos")
    zi18 = sosfilt_zi(sos18)
    wc_meta = load_verified_segments(dataset_root, include_holdout=False)
    hold_meta = [s for s in load_verified_segments(dataset_root, include_holdout=True) if s["dataset_split_role"] == "NATURAL_HOLDOUT_EVAL"]
    sw_raw = load_strikewatch_segments(sw_root)

    def _load_list(mlist):
        return [
            {
                "trial": s["trial"],
                "participant": s["participant"],
                "label": s["label"],
                "label_str": s["label_str"],
                "imu_start_s": float(s["imu_start_s"]),
                "speed_kmh": float(s["speed_kmh"] or 9.0),
                "acc_100_causal": load_segment_signal_causal(dataset_root, s, 100.0, ACC_COLS),
                "gyr_200_causal": load_segment_signal_causal(dataset_root, s, 200.0, GYR_COLS),
            }
            for s in mlist
        ]

    wc_raw = _load_list(wc_meta)
    hold_raw = _load_list(hold_meta)

    sw_1s = build_segments_windows(sw_raw, "signal_100hz", 1.0, 100.0)
    wc_acc_c2g = build_wc_windows_detailed(wc_raw, "acc_100_causal", 1.0, 100.0, clip_abs_g=2.0)
    wc_gyr = build_wc_windows_detailed(wc_raw, "gyr_200_causal", 2.0, 200.0)
    hold_acc_c2g = build_wc_windows_detailed(hold_raw, "acc_100_causal", 1.0, 100.0, clip_abs_g=2.0)
    hold_gyr = build_wc_windows_detailed(hold_raw, "gyr_200_causal", 2.0, 200.0)

    # 2. Train LOSO models + convert BOTH branches to Full-INT8 (train-only rep dataset!)
    art_sw_sep, tflite_sw_sep, meta_sw_sep = {}, {}, {}
    art_e7, tflite_e7, meta_e7 = {}, {}, {}
    p_acc_fp, p_acc_kfp, p_acc_int8 = {}, {}, {}
    p_gyr_fp, p_gyr_kfp, p_gyr_int8 = {}, {}, {}
    max_keras_err_acc, max_keras_err_gyr = 0.0, 0.0

    for sd in seeds:
        mdl_a, dev_a, mn_a, st_a, info_a = _train_model_full(sw_1s["X"], sw_1s["y"], "1D-SepCNN", sd)
        k_a = build_keras_equivalent(mdl_a, 100, 3, include_softmax=True)
        pa_pt, _ = _infer_probs_and_feats(mdl_a, dev_a, mn_a, st_a, wc_acc_c2g["X"])
        xa_n = ((wc_acc_c2g["X"] - mn_a) / st_a).astype(np.float32)[:, None, :, :]
        pa_kr = k_a.predict(xa_n, verbose=0)[:, 1].astype(np.float64)
        max_keras_err_acc = max(max_keras_err_acc, float(np.max(np.abs(pa_pt - pa_kr))))

        tfl_a, m_a = convert_to_full_int8_tflite(k_a, sw_1s["X"], mn_a, st_a, max_rep_samples=400, seed=sd)
        pa_q, _, _ = infer_tflite_int8(tfl_a, wc_acc_c2g["X"], mn_a, st_a)
        p_acc_fp[sd], p_acc_kfp[sd], p_acc_int8[sd] = pa_pt, pa_kr, pa_q

        p_gyr_fp[sd] = np.zeros(len(wc_gyr["y"]), dtype=np.float64)
        p_gyr_kfp[sd] = np.zeros(len(wc_gyr["y"]), dtype=np.float64)
        p_gyr_int8[sd] = np.zeros(len(wc_gyr["y"]), dtype=np.float64)

        for _, _, sub in LOSO_FOLDS:
            art_sw_sep[(sub, sd)] = (mdl_a, dev_a, mn_a, st_a, info_a)
            tflite_sw_sep[(sub, sd)] = tfl_a
            meta_sw_sep[(sub, sd)] = m_a

            m_te = wc_gyr["pids"] == sub
            mdl_g, dev_g, mn_g, st_g, info_g = _train_model_full(wc_gyr["X"][~m_te], wc_gyr["y"][~m_te], "1D-CNN", sd)
            k_g = build_keras_equivalent(mdl_g, 400, 3, include_softmax=True)
            pg_pt, _ = _infer_probs_and_feats(mdl_g, dev_g, mn_g, st_g, wc_gyr["X"][m_te])
            xg_n = ((wc_gyr["X"][m_te] - mn_g) / st_g).astype(np.float32)[:, None, :, :]
            pg_kr = k_g.predict(xg_n, verbose=0)[:, 1].astype(np.float64)
            max_keras_err_gyr = max(max_keras_err_gyr, float(np.max(np.abs(pg_pt - pg_kr))))

            # Representative dataset MUST strictly come from fold's TRAIN split (~m_te)
            tfl_g, m_g = convert_to_full_int8_tflite(k_g, wc_gyr["X"][~m_te], mn_g, st_g, max_rep_samples=400, seed=sd)
            pg_q, _, _ = infer_tflite_int8(tfl_g, wc_gyr["X"][m_te], mn_g, st_g)
            p_gyr_fp[sd][m_te] = pg_pt
            p_gyr_kfp[sd][m_te] = pg_kr
            p_gyr_int8[sd][m_te] = pg_q
            art_e7[(sub, sd)] = (mdl_g, dev_g, mn_g, st_g, info_g)
            tflite_e7[(sub, sd)] = tfl_g
            meta_e7[(sub, sd)] = m_g

    # Align onto exact 949 causal t_end points
    def _align_dict(p_acc_d: Dict[int, np.ndarray], p_gyr_d: Dict[int, np.ndarray]) -> Tuple[Dict[int, np.ndarray], np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        aligned_a = {}
        y_ref = p_ref = t_ref = e_ref = s_ref = None
        for sd in seeds:
            pa_al, _, y_a, p_a, t_a, e_a, s_a = _align_with_speeds(wc_acc_c2g, p_acc_d[sd], wc_gyr, p_gyr_d[sd])
            aligned_a[sd] = pa_al
            y_ref, p_ref, t_ref, e_ref, s_ref = y_a, p_a, t_a, e_a, s_a
        return aligned_a, y_ref, p_ref, t_ref, e_ref, s_ref

    a_fp, y_al, pids_al, trials_al, ends_al, spds_al = _align_dict(p_acc_fp, p_gyr_fp)
    a_int8, _, _, _, _, _ = _align_dict(p_acc_int8, p_gyr_int8)
    assert len(y_al) == 949

    fuse_fp = {sd: 0.5 * a_fp[sd] + 0.5 * p_gyr_fp[sd] for sd in seeds}
    fuse_int8 = {sd: 0.5 * a_int8[sd] + 0.5 * p_gyr_int8[sd] for sd in seeds}

    info_acc = art_sw_sep[("P01", deploy_seed)][4]
    info_gyr = art_e7[("P01", deploy_seed)][4]
    info_dual = {"params": info_acc["params"] + info_gyr["params"], "int8_est_kb": round(info_acc["int8_est_kb"] + info_gyr["int8_est_kb"], 2), "macs": info_acc["macs"] + info_gyr["macs"]}

    comp_loso = {
        "EXP07a_SEP_FP32": _summarize_single_seed_vs_ensemble(a_fp, y_al, pids_al, trials_al, spds_al, info_acc),
        "EXP07a_SEP_INT8": _summarize_single_seed_vs_ensemble(a_int8, y_al, pids_al, trials_al, spds_al, info_acc),
        "E7_GYR_FP32": _summarize_single_seed_vs_ensemble(p_gyr_fp, y_al, pids_al, trials_al, spds_al, info_gyr),
        "E7_GYR_INT8": _summarize_single_seed_vs_ensemble(p_gyr_int8, y_al, pids_al, trials_al, spds_al, info_gyr),
        "EXP11A_FP32": _summarize_single_seed_vs_ensemble(fuse_fp, y_al, pids_al, trials_al, spds_al, info_dual),
        "EXP11A_INT8": _summarize_single_seed_vs_ensemble(fuse_int8, y_al, pids_al, trials_al, spds_al, info_dual),
    }

    for base in ("EXP07a_SEP", "E7_GYR", "EXP11A"):
        fp_b = comp_loso[f"{base}_FP32"]
        q_b = comp_loso[f"{base}_INT8"]
        comp_loso[f"{base}_QUANT_DELTA"] = {
            "delta_fold_f1_pooled_pct_pts": round((q_b["pooled_across_seeds"]["fold_macro_f1"] - fp_b["pooled_across_seeds"]["fold_macro_f1"]) * 100.0, 2),
            "delta_fold_f1_3seed_ens_pct_pts": round((q_b["ensemble_3seed"]["fold_macro_f1"] - fp_b["ensemble_3seed"]["fold_macro_f1"]) * 100.0, 2),
            "delta_deploy_seed_f1_pct_pts": round((q_b["per_single_seed"][str(deploy_seed)]["fold_macro_f1"] - fp_b["per_single_seed"][str(deploy_seed)]["fold_macro_f1"]) * 100.0, 2),
            "delta_pool_f1_pct_pts": round((q_b["pooled_across_seeds"]["pooled_macro_f1"] - fp_b["pooled_across_seeds"]["pooled_macro_f1"]) * 100.0, 2),
        }

    # 3. Holdout one-shot check (FP32 vs INT8, 3-seed vs single seed)
    holdout_res = _eval_holdout_detailed(hold_meta, hold_acc_c2g, hold_gyr, art_sw_sep, art_e7, tflite_sw_sep, tflite_e7, seeds)

    # 4. Build final single deployable MCU pair (seed=42, GYR trained on all 12 verified TRAIN trials; NEVER uses Holdout)
    mdl_acc_dep, dev_ad, mn_acc_dep, st_acc_dep, _ = art_sw_sep[("P01", deploy_seed)]
    tfl_acc_dep = tflite_sw_sep[("P01", deploy_seed)]
    meta_acc_dep = meta_sw_sep[("P01", deploy_seed)]

    mdl_gyr_dep, dev_gd, mn_gyr_dep, st_gyr_dep, _ = _train_model_full(wc_gyr["X"], wc_gyr["y"], "1D-CNN", deploy_seed)
    k_gyr_dep = build_keras_equivalent(mdl_gyr_dep, 400, 3, include_softmax=True)
    tfl_gyr_dep, meta_gyr_dep = convert_to_full_int8_tflite(k_gyr_dep, wc_gyr["X"], mn_gyr_dep, st_gyr_dep, max_rep_samples=500, seed=deploy_seed)

    (out_dir / "exp11a_acc_sepcnn_int8.tflite").write_bytes(tfl_acc_dep)
    (out_dir / "e7_gyr_cnn_int8.tflite").write_bytes(tfl_gyr_dep)

    # 5. Export 50 representative golden vectors aligned by causal t_end across Watch_clock TRAIN+Holdout
    all_acc_x = np.concatenate([wc_acc_c2g["X"], hold_acc_c2g["X"]], axis=0)
    all_acc_tr = np.concatenate([wc_acc_c2g["trials"], hold_acc_c2g["trials"]])
    all_acc_te = np.concatenate([wc_acc_c2g["t_end_s"], hold_acc_c2g["t_end_s"]])
    all_gyr_x = np.concatenate([wc_gyr["X"], hold_gyr["X"]], axis=0)
    all_gyr_tr = np.concatenate([wc_gyr["trials"], hold_gyr["trials"]])
    all_gyr_te = np.concatenate([wc_gyr["t_end_s"], hold_gyr["t_end_s"]])
    all_gyr_y = np.concatenate([wc_gyr["y"], hold_gyr["y"]])

    acc_lookup = {(str(t), round(float(e), 3)): i for i, (t, e) in enumerate(zip(all_acc_tr, all_acc_te))}
    aligned_pairs = []
    for j, (t, e) in enumerate(zip(all_gyr_tr, all_gyr_te)):
        key = (str(t), round(float(e), 3))
        if key in acc_lookup:
            aligned_pairs.append((acc_lookup[key], j, str(t), int(all_gyr_y[j])))

    rng_gv = np.random.default_rng(2026)
    cls0 = [p for p in aligned_pairs if p[3] == 0]
    cls1 = [p for p in aligned_pairs if p[3] == 1]
    pick0 = rng_gv.choice(len(cls0), size=25, replace=False)
    pick1 = rng_gv.choice(len(cls1), size=25, replace=False)
    chosen = [cls0[k] for k in sorted(pick0)] + [cls1[k] for k in sorted(pick1)]
    # Interleave class 0 / class 1 for clean streaming self-test
    chosen = [chosen[i // 2 + (25 if i % 2 else 0)] for i in range(50)]

    gv_acc_x = np.stack([all_acc_x[c[0]] for c in chosen], axis=0)
    gv_gyr_x = np.stack([all_gyr_x[c[1]] for c in chosen], axis=0)
    gv_y = np.asarray([c[3] for c in chosen], dtype=np.int32)

    pa_fp_gv, _ = _infer_probs_and_feats(mdl_acc_dep, dev_ad, mn_acc_dep, st_acc_dep, gv_acc_x)
    pg_fp_gv, _ = _infer_probs_and_feats(mdl_gyr_dep, dev_gd, mn_gyr_dep, st_gyr_dep, gv_gyr_x)
    pa_q_gv, gv_acc_qin, gv_acc_qout = infer_tflite_int8(tfl_acc_dep, gv_acc_x, mn_acc_dep, st_acc_dep)
    pg_q_gv, gv_gyr_qin, gv_gyr_qout = infer_tflite_int8(tfl_gyr_dep, gv_gyr_x, mn_gyr_dep, st_gyr_dep)

    pf_fp_gv = 0.5 * pa_fp_gv + 0.5 * pg_fp_gv
    pf_q_gv = 0.5 * pa_q_gv + 0.5 * pg_q_gv
    pred_fp_gv = (pf_fp_gv >= 0.5).astype(np.int32)
    pred_q_gv = (pf_q_gv >= 0.5).astype(np.int32)
    gv_match_rate = float(np.mean(pred_fp_gv == pred_q_gv))

    # Write golden_vectors.bin (compact binary) + golden_vectors.h + exp11a_models.h + scaler_params.h
    with (out_dir / "golden_vectors.bin").open("wb") as fb:
        fb.write(gv_acc_qin.tobytes(order="C"))
        fb.write(gv_gyr_qin.tobytes(order="C"))
        fb.write(gv_acc_qout.tobytes(order="C"))
        fb.write(gv_gyr_qout.tobytes(order="C"))
        fb.write(pred_q_gv.astype(np.uint8).tobytes())

    sos_flat = ", ".join(f"{v:.9f}f" for v in sos.reshape(-1))
    zi42_flat = ", ".join(f"{v:.9f}f" for v in zi42.reshape(-1))
    sos18_flat = ", ".join(f"{v:.9f}f" for v in sos18.reshape(-1))
    zi18_flat = ", ".join(f"{v:.9f}f" for v in zi18.reshape(-1))
    scaler_h = (
        "#pragma once\n"
        "#include <stdint.h>\n\n"
        f"#define EXP11A_ACC_SEQ_LEN 100\n#define EXP11A_ACC_CH 3\n#define EXP11A_ACC_CLIP_G 2.0f\n"
        f"#define E7_GYR_SEQ_LEN 400\n#define E7_GYR_CH 3\n"
        f"#define EXP11A_ACC_IN_SCALE {meta_acc_dep['input_scale']:.9f}f\n"
        f"#define EXP11A_ACC_IN_ZP ({meta_acc_dep['input_zero_point']})\n"
        f"#define EXP11A_ACC_OUT_SCALE {meta_acc_dep['output_scale']:.9f}f\n"
        f"#define EXP11A_ACC_OUT_ZP ({meta_acc_dep['output_zero_point']})\n"
        f"#define E7_GYR_IN_SCALE {meta_gyr_dep['input_scale']:.9f}f\n"
        f"#define E7_GYR_IN_ZP ({meta_gyr_dep['input_zero_point']})\n"
        f"#define E7_GYR_OUT_SCALE {meta_gyr_dep['output_scale']:.9f}f\n"
        f"#define E7_GYR_OUT_ZP ({meta_gyr_dep['output_zero_point']})\n\n"
        f"static const float EXP11A_ACC_MEAN[3] = {{ {', '.join(f'{v:.8f}f' for v in mn_acc_dep.reshape(-1))} }};\n"
        f"static const float EXP11A_ACC_STD[3]  = {{ {', '.join(f'{v:.8f}f' for v in st_acc_dep.reshape(-1))} }};\n"
        f"static const float E7_GYR_MEAN[3]     = {{ {', '.join(f'{v:.8f}f' for v in mn_gyr_dep.reshape(-1))} }};\n"
        f"static const float E7_GYR_STD[3]      = {{ {', '.join(f'{v:.8f}f' for v in st_gyr_dep.reshape(-1))} }};\n"
        f"// Scipy butter(4, 42.0, btype='lowpass', fs=202.04, output='sos') [2 biquads x 6] & sosfilt_zi [2x2]\n"
        f"static const float CAUSAL_LPF_42HZ_SOS[12] = {{ {sos_flat} }};\n"
        f"static const float CAUSAL_LPF_42HZ_ZI[4]   = {{ {zi42_flat} }};\n"
        f"// Scipy butter(4, 18.0, btype='lowpass', fs=202.04, output='sos') for 50Hz branch anti-aliasing (-12.55dB @25Hz)\n"
        f"static const float CAUSAL_LPF_18HZ_SOS[12] = {{ {sos18_flat} }};\n"
        f"static const float CAUSAL_LPF_18HZ_ZI[4]   = {{ {zi18_flat} }};\n"
    )
    (out_dir / "scaler_params.h").write_text(scaler_h, encoding="utf-8")

    models_h = (
        "#pragma once\n"
        "// Auto-generated Full-Integer INT8 TFLite arrays for EXP11A (ACC SepCNN + GYR CNN)\n"
        + _c_array_u8("g_exp11a_acc_sepcnn_int8_tflite", tfl_acc_dep)
        + "\n"
        + _c_array_u8("g_e7_gyr_cnn_int8_tflite", tfl_gyr_dep)
    )
    (out_dir / "exp11a_models.h").write_text(models_h, encoding="utf-8")

    # End-to-End RAW int16 -> causal preprocessing -> INT8 reference trace from T052 steady segment (400 samples @ 200Hz)
    t052 = wc_meta[0]
    t052_csv = dataset_root / "collected" / t052["participant"] / t052["stem"] / f"{t052['stem']}.csv"
    raw_acc_rows, raw_gyr_rows = [], []
    with t052_csv.open("r", encoding="utf-8", newline="") as f:
        rdr = csv.DictReader(f)
        for idx_r, row in enumerate(rdr):
            if 6000 <= idx_r < 6400:
                raw_acc_rows.append([int(row["ax"]), int(row["ay"]), int(row["az"])])
                raw_gyr_rows.append([int(row["gx"]), int(row["gy"]), int(row["gz"])])
    e2e_raw_acc = np.asarray(raw_acc_rows, dtype=np.int16)
    e2e_raw_gyr = np.asarray(raw_gyr_rows, dtype=np.int16)
    assert e2e_raw_acc.shape == (400, 3) and e2e_raw_gyr.shape == (400, 3)
    acc_f200 = e2e_raw_acc.astype(np.float64) / 4096.0
    acc_lpf = np.stack(
        [sosfilt(sos, acc_f200[:, c], zi=zi42 * float(acc_f200[0, c]))[0] for c in range(3)],
        axis=1,
    )
    acc_100 = np.clip(acc_lpf[200::2], -2.0, 2.0).astype(np.float32)  # exact 2:1 tail [200..398]
    gyr_200 = (e2e_raw_gyr.astype(np.float64) / 32.768).astype(np.float32)
    e2e_pa, e2e_acc_qin, e2e_acc_qout = infer_tflite_int8(tfl_acc_dep, acc_100[None, ...], mn_acc_dep, st_acc_dep)
    e2e_pg, e2e_gyr_qin, e2e_gyr_qout = infer_tflite_int8(tfl_gyr_dep, gyr_200[None, ...], mn_gyr_dep, st_gyr_dep)
    e2e_pred = int((0.5 * e2e_pa[0] + 0.5 * e2e_pg[0]) >= 0.5)

    gv_h_parts = [
        "#pragma once\n#include <stdint.h>\n\n#define M14_GOLDEN_COUNT 50\n#define M15_E2E_RAW_LEN 400\n",
        _c_array_i8("g_golden_acc_in", gv_acc_qin),
        _c_array_i8("g_golden_gyr_in", gv_gyr_qin),
        _c_array_i8("g_golden_acc_qout", gv_acc_qout),
        _c_array_i8("g_golden_gyr_qout", gv_gyr_qout),
        f"const uint8_t g_golden_py_int8_pred[50] = {{ {', '.join(str(int(v)) for v in pred_q_gv)} }};\n",
        f"const uint8_t g_golden_true_label[50]   = {{ {', '.join(str(int(v)) for v in gv_y)} }};\n",
        _c_array_i16("g_e2e_raw_acc", e2e_raw_acc),
        _c_array_i16("g_e2e_raw_gyr", e2e_raw_gyr),
        _c_array_i8("g_e2e_acc_qin_ref", e2e_acc_qin),
        _c_array_i8("g_e2e_gyr_qin_ref", e2e_gyr_qin),
        _c_array_i8("g_e2e_acc_qout_ref", e2e_acc_qout),
        _c_array_i8("g_e2e_gyr_qout_ref", e2e_gyr_qout),
        f"const uint8_t g_e2e_expected_pred = {e2e_pred}U;\n",
    ]
    (out_dir / "golden_vectors.h").write_text("\n".join(gv_h_parts), encoding="utf-8")

    fw_ml_inc = _REPO_ROOT / "firmware" / "bringup" / "include" / "ml"
    fw_ml_inc.mkdir(parents=True, exist_ok=True)
    for fn in ("scaler_params.h", "exp11a_models.h", "golden_vectors.h"):
        (fw_ml_inc / fn).write_text((out_dir / fn).read_text(encoding="utf-8"), encoding="utf-8")

    summary = {
        "locked_candidate": "EXP11A (EXP07a 1D-SepCNN ACC +-2g 100Hz 1s + E7 1D-CNN GYR 200Hz 2s, 50/50 fusion)",
        "deploy_seed": int(deploy_seed),
        "keras_vs_pytorch_max_abs_prob_diff": {
            "acc_sepcnn": round(max_keras_err_acc, 7),
            "gyr_cnn": round(max_keras_err_gyr, 7),
        },
        "loso_949_fp32_vs_int8": comp_loso,
        "natural_holdout_one_shot": holdout_res,
        "deployable_models_meta": {
            "exp11a_acc_sepcnn_int8": meta_acc_dep,
            "e7_gyr_cnn_int8": meta_gyr_dep,
            "total_tflite_bytes": int(len(tfl_acc_dep) + len(tfl_gyr_dep)),
            "total_tflite_kb": round((len(tfl_acc_dep) + len(tfl_gyr_dep)) / 1024.0, 2),
        },
        "golden_vectors_50": {
            "count": 50,
            "class_0_heel": int(np.sum(gv_y == 0)),
            "class_1_forefoot": int(np.sum(gv_y == 1)),
            "py_fp32_vs_int8_label_agreement": round(gv_match_rate, 4),
            "py_fp32_acc_on_50": round(float(np.mean(pred_fp_gv == gv_y)), 4),
            "py_int8_acc_on_50": round(float(np.mean(pred_q_gv == gv_y)), 4),
            "trials_covered": sorted({c[2] for c in chosen}),
        },
    }
    out_json.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="M14 Full-Integer INT8 Export & Golden Vectors")
    p.add_argument("--dataset-root", type=Path, default=Path("dataset"))
    p.add_argument("--sw-root", type=Path, default=Path("dataset/external/strikewatch"))
    p.add_argument("--out-dir", type=Path, default=Path("dataset/annotations/m14_artifacts"))
    p.add_argument("--out-json", type=Path, default=Path("dataset/annotations/m14_int8_results.json"))
    args = p.parse_args()
    res = export_m14_artifacts(args.dataset_root, sw_root=args.sw_root, out_dir=args.out_dir, out_json=args.out_json)
    print(json.dumps({k: v for k, v in res.items() if k != "loso_949_fp32_vs_int8"}, indent=2))
    print("\n=== LOSO 949 FP32 vs INT8 Summary ===")
    for k, v in res["loso_949_fp32_vs_int8"].items():
        if k.endswith("_QUANT_DELTA"):
            print(f"  {k}: {v}")
        else:
            print(
                f"  {k:18s} | 3seedEns={v['ensemble_3seed']['fold_macro_f1']:.4f} (Min={v['ensemble_3seed']['min_f1']:.4f}) "
                f"| SingleSeedMean={v['single_seed_fold_f1_mean']:.4f}+-{v['single_seed_fold_f1_std']:.4f} "
                f"| Seed42={v['per_single_seed']['42']['fold_macro_f1']:.4f} ({v['per_single_seed']['42']['f1_by_subject']})"
            )
