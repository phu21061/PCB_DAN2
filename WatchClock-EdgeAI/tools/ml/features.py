"""Time-domain, jerk, and frequency-domain tabular feature extraction for Random Forest."""

from __future__ import annotations

from typing import List, Tuple

import numpy as np


def _window_channel_features(sig_1d: np.ndarray, fs: float) -> List[float]:
    n = len(sig_1d)
    mean_v = float(np.mean(sig_1d))
    centered = sig_1d - mean_v
    m2 = float(np.mean(centered * centered))
    std_v = float(np.sqrt(m2))
    rms_v = float(np.sqrt(np.mean(sig_1d * sig_1d)))
    min_v = float(np.min(sig_1d))
    max_v = float(np.max(sig_1d))
    p2p_v = max_v - min_v
    if std_v > 1e-6:
        skew_v = float(np.mean(centered * centered * centered) / (m2 * std_v))
        kurt_v = float(np.mean((centered * centered) ** 2) / (m2 * m2) - 3.0)
    else:
        skew_v = 0.0
        kurt_v = 0.0

    zcr = float(np.sum(np.diff(np.signbit(centered))) / max(1, n - 1))
    jerk_rms = float(np.sqrt(np.mean(np.square(np.diff(sig_1d) * fs)))) if n > 1 else 0.0

    freqs = np.fft.rfftfreq(n, d=1.0 / fs)
    spec = np.abs(np.fft.rfft(centered))
    pwr = spec * spec
    total_pwr = float(np.sum(pwr)) + 1e-9
    dom_freq = float(freqs[int(np.argmax(pwr))]) if len(pwr) > 1 else 0.0

    b1 = float(np.sum(pwr[(freqs >= 0.5) & (freqs < 2.5)]) / total_pwr)
    b2 = float(np.sum(pwr[(freqs >= 2.5) & (freqs < 6.0)]) / total_pwr)
    b3 = float(np.sum(pwr[(freqs >= 6.0) & (freqs <= 25.0)]) / total_pwr)

    return [mean_v, std_v, rms_v, min_v, max_v, p2p_v, skew_v, kurt_v, zcr, jerk_rms, dom_freq, b1, b2, b3]


FEAT_SUFFIXES: Tuple[str, ...] = (
    "mean", "std", "rms", "min", "max", "p2p", "skew", "kurt", "zcr", "jerk_rms", "dom_freq", "b1", "b2", "b3"
)


def get_tabular_feature_names(channels: Tuple[str, ...]) -> List[str]:
    """Return ordered human-readable feature names matching extract_tabular_features columns."""
    names: List[str] = []
    for c in channels:
        for s in FEAT_SUFFIXES:
            names.append(f"{c}_{s}")
    if all(a in channels for a in ("ax", "ay", "az")):
        for s in FEAT_SUFFIXES:
            names.append(f"a_mag_{s}")
    if all(g in channels for g in ("gx", "gy", "gz")):
        for s in FEAT_SUFFIXES:
            names.append(f"g_mag_{s}")
    return names


def extract_tabular_features(X_windows: np.ndarray, fs: float, channels: Tuple[str, ...]) -> np.ndarray:
    """
    Extract domain-invariant time + jerk + spectral features from (N, T, C) windows.
    Never uses metadata, trial ID, speed, or filename.
    """
    feats: List[List[float]] = []
    has_acc = all(a in channels for a in ("ax", "ay", "az"))
    has_gyr = all(g in channels for g in ("gx", "gy", "gz"))

    for w in X_windows:
        row: List[float] = []
        for c_idx in range(w.shape[1]):
            row.extend(_window_channel_features(w[:, c_idx], fs=fs))
        if has_acc:
            ax_i, ay_i, az_i = channels.index("ax"), channels.index("ay"), channels.index("az")
            a_mag = np.sqrt(w[:, ax_i] ** 2 + w[:, ay_i] ** 2 + w[:, az_i] ** 2)
            row.extend(_window_channel_features(a_mag, fs=fs))
        if has_gyr:
            gx_i, gy_i, gz_i = channels.index("gx"), channels.index("gy"), channels.index("gz")
            g_mag = np.sqrt(w[:, gx_i] ** 2 + w[:, gy_i] ** 2 + w[:, gz_i] ** 2)
            row.extend(_window_channel_features(g_mag, fs=fs))
        feats.append(row)

    return np.asarray(feats, dtype=np.float32)
