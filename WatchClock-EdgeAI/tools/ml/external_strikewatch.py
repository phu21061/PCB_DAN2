"""StrikeWatch (arXiv:2510.24738) Dataset Adapter & Cross-Dataset LOSO Experiments (EXP01..EXP05)."""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import torch
import torch.nn as nn

from .dataset_v1 import (
    ACC_COLS,
    LOSO_FOLDS,
    load_segment_signal_resampled,
    load_verified_segments,
    slice_windows,
)
from .models import (
    TinyML1DCNN,
    TinyML1DSepCNN,
    count_model_params,
    estimate_cnn_macs,
    estimate_sepcnn_macs,
)
from .run_baseline import _compute_metrics, set_global_seed

G_MS2 = 9.80665
SW_TO_STD_LABEL = {"heelstrike": 0, "forefootstrike": 1}


def load_strikewatch_segments(sw_root: Path) -> List[Dict[str, Any]]:
    """
    Load all 24 raw CSV sessions from StrikeWatch (12 subjects, 100 Hz, ACC m/s^2 -> g).
    Maps heelstrike -> 0 (HEEL), forefootstrike -> 1 (FOREFOOT) matching watch_clock.
    Preserves raw files unmodified on disk.
    """
    csv_dir = Path(sw_root) / "data" / "csv"
    if not csv_dir.exists():
        raise FileNotFoundError(f"Missing StrikeWatch CSV dir: {csv_dir}")

    segments: List[Dict[str, Any]] = []
    for p_idx in range(1, 13):
        pid = f"SW_P{p_idx:02d}"
        for lbl_key, lbl_int in SW_TO_STD_LABEL.items():
            fp = csv_dir / f"person{p_idx}_{lbl_key}.csv"
            arr = np.loadtxt(fp, delimiter=",", skiprows=1, dtype=np.float32)[:, :3]
            sig_g = (arr / G_MS2).astype(np.float32)
            segments.append({
                "trial": f"{pid}_{lbl_key[:4].upper()}",
                "participant": pid,
                "label": lbl_int,
                "label_str": "HEEL" if lbl_int == 0 else "FOREFOOT",
                "signal_100hz": sig_g,
            })
    return segments


def _build_windows_from_segments(
    segments: List[Dict[str, Any]],
    window_s: float = 1.0,
    hz: float = 100.0,
    overlap: float = 0.5,
) -> Tuple[np.ndarray, np.ndarray, List[str], List[str]]:
    xs, ys, pids, trials = [], [], [], []
    for seg in segments:
        Xw, yw = slice_windows(seg["signal_100hz"], seg["label"], window_s=window_s, hz=hz, overlap=overlap)
        if len(Xw) == 0:
            continue
        xs.append(Xw)
        ys.append(yw)
        pids.extend([seg["participant"]] * len(Xw))
        trials.extend([seg["trial"]] * len(Xw))
    return np.concatenate(xs, axis=0), np.concatenate(ys, axis=0), pids, trials


def _normalize_train_test(
    X_train: np.ndarray,
    X_test: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    mean = X_train.mean(axis=(0, 1), keepdims=True)
    std = np.maximum(1e-6, X_train.std(axis=(0, 1), keepdims=True))
    return (
        ((X_train - mean) / std).astype(np.float32),
        ((X_test - mean) / std).astype(np.float32),
        mean,
        std,
    )


def _instantiate_arch(arch: str, in_channels: int = 3) -> Tuple[nn.Module, int]:
    if arch == "1D-CNN":
        return TinyML1DCNN(in_channels=in_channels, num_classes=2), estimate_cnn_macs(in_channels, 100, 2)
    if arch == "1D-SepCNN":
        return TinyML1DSepCNN(in_channels=in_channels, num_classes=2), estimate_sepcnn_macs(in_channels, 100, 2)
    raise ValueError(f"Unknown arch: {arch}")


def _train_model(
    X_train: np.ndarray,
    y_train: np.ndarray,
    arch: str,
    seed: int,
    epochs: int = 30,
    lr: float = 1e-3,
    batch_size: Optional[int] = None,
    sample_weights: Optional[np.ndarray] = None,
    init_state: Optional[Dict[str, torch.Tensor]] = None,
) -> Tuple[nn.Module, torch.device, Dict[str, Any]]:
    set_global_seed(seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    model, macs = _instantiate_arch(arch, in_channels=int(X_train.shape[2]))
    if init_state is not None:
        model.load_state_dict(init_state, strict=True)
    model = model.to(device)

    x_t = torch.from_numpy(np.transpose(X_train, (0, 2, 1))).float()
    y_t = torch.from_numpy(y_train).long()
    counts = np.bincount(y_train, minlength=2).astype(np.float32)
    cls_w = counts.sum() / np.maximum(1.0, 2.0 * counts)
    criterion = nn.CrossEntropyLoss(weight=torch.from_numpy(cls_w).to(device))
    optimizer = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-4)

    n_tr = len(x_t)
    bs = int(batch_size) if batch_size is not None else (64 if n_tr > 2000 else 32)
    rng = np.random.default_rng(seed)
    p_dist = (sample_weights / sample_weights.sum()) if sample_weights is not None else None

    model.train()
    for _ in range(epochs):
        if p_dist is not None:
            order = torch.from_numpy(rng.choice(n_tr, size=n_tr, replace=True, p=p_dist)).long()
        else:
            order = torch.randperm(n_tr)
        for idx in order.split(bs):
            bx, by = x_t[idx].to(device), y_t[idx].to(device)
            optimizer.zero_grad()
            loss = criterion(model(bx), by)
            loss.backward()
            optimizer.step()

    n_params = count_model_params(model)
    buf = io.BytesIO()
    torch.save(model.state_dict(), buf)
    info = {
        "params": n_params,
        "fp32_kb": round(len(buf.getvalue()) / 1024.0, 2),
        "int8_est_kb": round(n_params / 1024.0, 2),
        "macs": macs,
    }
    return model, device, info


def _eval_model(model: nn.Module, device: torch.device, X_test: np.ndarray, y_test: np.ndarray) -> Tuple[Dict[str, Any], np.ndarray]:
    x_t = torch.from_numpy(np.transpose(X_test, (0, 2, 1))).float().to(device)
    model.eval()
    with torch.no_grad():
        preds = np.argmax(model(x_t).cpu().numpy(), axis=1)
    return _compute_metrics(y_test, preds), preds


def _agg_seed_fold_list(folds: List[Dict[str, Any]]) -> Dict[str, Any]:
    # folds: list of per-subject dicts, each has 'f1_mean', 'acc_mean', 'bal_acc_mean', 'seed_runs'
    f1s = [f["f1_mean"] for f in folds]
    accs = [f["acc_mean"] for f in folds]
    bals = [f["bal_acc_mean"] for f in folds]
    raw = [r for f in folds for r in f["seed_runs"]]
    cm = np.sum([np.array(r["confusion_matrix"]) for r in raw], axis=0)
    return {
        "acc_mean": round(float(np.mean(accs)), 4),
        "acc_std": round(float(np.std(accs)), 4),
        "bal_acc_mean": round(float(np.mean(bals)), 4),
        "bal_acc_std": round(float(np.std(bals)), 4),
        "f1_mean": round(float(np.mean(f1s)), 4),
        "f1_std": round(float(np.std(f1s)), 4),
        "min_f1": round(float(min(f1s)), 4),
        "f1_by_subject": {f["test_subject"]: f["f1_mean"] for f in folds},
        "heel_rec_mean": round(float(np.mean([r["heel_recall"] for r in raw])), 4),
        "ff_rec_mean": round(float(np.mean([r["forefoot_recall"] for r in raw])), 4),
        "confusion_matrix_sum": cm.tolist(),
        "params": raw[0]["params"],
        "fp32_kb": raw[0]["fp32_kb"],
        "int8_est_kb": raw[0]["int8_est_kb"],
        "macs": raw[0]["macs"],
    }


def _wrap_fold(subject: str, seed_runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "test_subject": subject,
        "acc_mean": round(float(np.mean([r["accuracy"] for r in seed_runs])), 4),
        "acc_std": round(float(np.std([r["accuracy"] for r in seed_runs])), 4),
        "bal_acc_mean": round(float(np.mean([r["balanced_accuracy"] for r in seed_runs])), 4),
        "f1_mean": round(float(np.mean([r["macro_f1"] for r in seed_runs])), 4),
        "f1_std": round(float(np.std([r["macro_f1"] for r in seed_runs])), 4),
        "seed_runs": seed_runs,
    }


def run_cross_dataset_experiments(
    dataset_root: Path,
    sw_root: Path = Path("dataset/external/strikewatch"),
    arches: Tuple[str, ...] = ("1D-CNN",),
    seeds: Tuple[int, ...] = (42, 101, 2026),
    epochs: int = 30,
    ft_epochs: int = 15,
    out_path: Path | None = None,
) -> Dict[str, Any]:
    torch.set_num_threads(4)
    sw_segs = load_strikewatch_segments(sw_root)
    wc_segs_raw = load_verified_segments(dataset_root, include_holdout=False)
    assert len(wc_segs_raw) == 12
    assert all(s["dataset_split_role"] == "TRAIN_CANDIDATE_LOSO" for s in wc_segs_raw)

    wc_segs = [
        {
            "trial": s["trial"],
            "participant": s["participant"],
            "label": s["label"],
            "label_str": s["label_str"],
            "signal_100hz": load_segment_signal_resampled(dataset_root, s, target_hz=100.0, channels=ACC_COLS),
        }
        for s in wc_segs_raw
    ]

    # Pre-slice all windows once at 100 Hz, W=1.0s, overlap=50%
    X_sw_all, y_sw_all, pids_sw, _ = _build_windows_from_segments(sw_segs, window_s=1.0, hz=100.0, overlap=0.5)
    X_wc_all, y_wc_all, pids_wc, trials_wc = _build_windows_from_segments(wc_segs, window_s=1.0, hz=100.0, overlap=0.5)
    pids_sw_arr = np.array(pids_sw)
    pids_wc_arr = np.array(pids_wc)

    out: Dict[str, Any] = {
        "common_config": "ACC_3axis_100Hz_W1.0s_overlap50",
        "seeds": list(seeds),
        "n_sw_windows": int(len(y_sw_all)),
        "n_wc_windows": int(len(y_wc_all)),
        "architectures": {},
    }
    if out_path is not None and out_path.exists():
        prev = json.loads(out_path.read_text(encoding="utf-8"))
        out["architectures"].update(prev.get("architectures", {}))

    for arch in arches:
        print(f"=== Running {arch} (EXP01..EXP05) ===", flush=True)

        # EXP01: StrikeWatch-only 12-fold LOSO
        exp01_folds = []
        for p_idx in range(1, 13):
            te_sub = f"SW_P{p_idx:02d}"
            m_te = pids_sw_arr == te_sub
            X_tr_n, X_te_n, _, _ = _normalize_train_test(X_sw_all[~m_te], X_sw_all[m_te])
            s_runs = []
            for sd in seeds:
                mdl, dev, minfo = _train_model(X_tr_n, y_sw_all[~m_te], arch=arch, seed=sd, epochs=epochs)
                met, _ = _eval_model(mdl, dev, X_te_n, y_sw_all[m_te])
                s_runs.append({"seed": sd, **met, **minfo})
            exp01_folds.append(_wrap_fold(te_sub, s_runs))
            print(f"  [{arch} EXP01] {te_sub}: F1={exp01_folds[-1]['f1_mean']:.3f} Acc={exp01_folds[-1]['acc_mean']:.3f}", flush=True)
        exp01_sum = _agg_seed_fold_list(exp01_folds)
        print(f"[{arch} EXP01 SW-LOSO] F1={exp01_sum['f1_mean']:.4f} min={exp01_sum['min_f1']:.4f}", flush=True)

        # EXP02: Train 100% StrikeWatch, Test Watch_clock (reported overall + per WC subject)
        # Pretrained weights are reused cleanly in EXP05!
        sw_mean = X_sw_all.mean(axis=(0, 1), keepdims=True)
        sw_std = np.maximum(1e-6, X_sw_all.std(axis=(0, 1), keepdims=True))
        X_sw_norm = ((X_sw_all - sw_mean) / sw_std).astype(np.float32)
        X_wc_norm_by_sw = ((X_wc_all - sw_mean) / sw_std).astype(np.float32)

        exp02_overall_seeds = []
        exp02_subj_runs: Dict[str, List[Dict[str, Any]]] = {"P01": [], "P02": [], "P03": []}
        pretrained_states: Dict[int, Dict[str, torch.Tensor]] = {}
        for sd in seeds:
            mdl, dev, minfo = _train_model(X_sw_norm, y_sw_all, arch=arch, seed=sd, epochs=epochs)
            pretrained_states[sd] = {k: v.cpu().clone() for k, v in mdl.state_dict().items()}
            met_all, _ = _eval_model(mdl, dev, X_wc_norm_by_sw, y_wc_all)
            exp02_overall_seeds.append({"seed": sd, **met_all, **minfo})
            for sub in ("P01", "P02", "P03"):
                ms = pids_wc_arr == sub
                met_s, _ = _eval_model(mdl, dev, X_wc_norm_by_sw[ms], y_wc_all[ms])
                exp02_subj_runs[sub].append({"seed": sd, **met_s, **minfo})
        exp02_folds = [_wrap_fold(sub, exp02_subj_runs[sub]) for sub in ("P01", "P02", "P03")]
        exp02_sum = _agg_seed_fold_list(exp02_folds)
        print(f"[{arch} EXP02 SW->WC] F1={exp02_sum['f1_mean']:.4f} ({exp02_sum['f1_by_subject']})", flush=True)

        # EXP03, EXP04, EXP05 across Watch_clock 3 LOSO folds
        exp03_folds, exp04_folds, exp05_folds = [], [], []
        for _, tr_subs, te_sub in LOSO_FOLDS:
            m_te = pids_wc_arr == te_sub
            m_tr = ~m_te
            X_wctr, y_wctr = X_wc_all[m_tr], y_wc_all[m_tr]
            X_wcte, y_wcte = X_wc_all[m_te], y_wc_all[m_te]

            # EXP03: Watch_clock ACC-only 100 Hz LOSO
            X3_tr, X3_te, _, _ = _normalize_train_test(X_wctr, X_wcte)
            r3 = []
            for sd in seeds:
                mdl, dev, minfo = _train_model(X3_tr, y_wctr, arch=arch, seed=sd, epochs=epochs)
                met, _ = _eval_model(mdl, dev, X3_te, y_wcte)
                r3.append({"seed": sd, **met, **minfo})
            exp03_folds.append(_wrap_fold(te_sub, r3))

            # EXP04: StrikeWatch + Watch_clock_train mixed with 50/50 domain+class balance
            X4_mix = np.concatenate([X_sw_all, X_wctr], axis=0)
            y4_mix = np.concatenate([y_sw_all, y_wctr], axis=0)
            dom4 = np.array([0] * len(y_sw_all) + [1] * len(y_wctr))
            w4 = np.zeros(len(y4_mix), dtype=np.float64)
            for d_id in (0, 1):
                for c_id in (0, 1):
                    mask = (dom4 == d_id) & (y4_mix == c_id)
                    if np.any(mask):
                        w4[mask] = 1.0 / float(np.sum(mask))
            X4_tr, X4_te, _, _ = _normalize_train_test(X4_mix, X_wcte)
            r4 = []
            for sd in seeds:
                mdl, dev, minfo = _train_model(X4_tr, y4_mix, arch=arch, seed=sd, epochs=epochs, sample_weights=w4)
                met, _ = _eval_model(mdl, dev, X4_te, y_wcte)
                r4.append({"seed": sd, **met, **minfo})
            exp04_folds.append(_wrap_fold(te_sub, r4))

            # EXP05: Pretrain on StrikeWatch (reusing EXP02), Fine-tune on Watch_clock_train
            X5_te_using_sw = ((X_wcte - sw_mean) / sw_std).astype(np.float32)
            X5_tr_using_sw = ((X_wctr - sw_mean) / sw_std).astype(np.float32)
            r5 = []
            for sd in seeds:
                mdl, dev, minfo = _train_model(
                    X5_tr_using_sw, y_wctr, arch=arch, seed=sd, epochs=ft_epochs, lr=3e-4, init_state=pretrained_states[sd]
                )
                met, _ = _eval_model(mdl, dev, X5_te_using_sw, y_wcte)
                r5.append({"seed": sd, **met, **minfo})
            exp05_folds.append(_wrap_fold(te_sub, r5))

        e3s = _agg_seed_fold_list(exp03_folds)
        e4s = _agg_seed_fold_list(exp04_folds)
        e5s = _agg_seed_fold_list(exp05_folds)
        print(f"[{arch} EXP03 WC-ACC]  F1={e3s['f1_mean']:.4f} ({e3s['f1_by_subject']})", flush=True)
        print(f"[{arch} EXP04 SW+WC]   F1={e4s['f1_mean']:.4f} ({e4s['f1_by_subject']})", flush=True)
        print(f"[{arch} EXP05 FT]      F1={e5s['f1_mean']:.4f} ({e5s['f1_by_subject']})", flush=True)

        out["architectures"][arch] = {
            "EXP01_SW_LOSO": {"summary": exp01_sum, "folds": exp01_folds},
            "EXP02_SW_TO_WC": {"summary": exp02_sum, "overall_seeds": exp02_overall_seeds, "folds": exp02_folds},
            "EXP03_WC_ACC_LOSO": {"summary": e3s, "folds": exp03_folds},
            "EXP04_SW_PLUS_WC_LOSO": {"summary": e4s, "folds": exp04_folds},
            "EXP05_SW_PRETRAIN_FT_LOSO": {"summary": e5s, "folds": exp05_folds},
        }

    if out_path is not None:
        out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="watch_clock x StrikeWatch Cross-Dataset Experiments")
    p.add_argument("--dataset-root", type=Path, default=Path("dataset"))
    p.add_argument("--sw-root", type=Path, default=Path("dataset/external/strikewatch"))
    p.add_argument("--arches", nargs="+", default=["1D-CNN"])
    p.add_argument("--out", type=Path, default=Path("dataset/annotations/strikewatch_cross_results.json"))
    args = p.parse_args()
    run_cross_dataset_experiments(args.dataset_root, sw_root=args.sw_root, arches=tuple(args.arches), out_path=args.out)
