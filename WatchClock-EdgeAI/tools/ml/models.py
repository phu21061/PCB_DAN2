"""Baseline models: Random Forest and TinyML-compatible small 1D-CNN (PyTorch)."""

from __future__ import annotations

from sklearn.ensemble import RandomForestClassifier
import torch
import torch.nn as nn


def build_random_forest(seed: int = 42) -> RandomForestClassifier:
    return RandomForestClassifier(
        n_estimators=200,
        max_depth=12,
        min_samples_leaf=3,
        class_weight="balanced_subsample",
        random_state=seed,
        n_jobs=1,
    )


class TinyML1DCNN(nn.Module):
    """
    Lightweight 1D-CNN matching ML_PIPELINE.md architecture for eventual TFLite Micro / CMSIS-NN deployment.
    Input shape: (B, C, T). Output logits: (B, 2).
    """

    def __init__(self, in_channels: int = 6, num_classes: int = 2) -> None:
        super().__init__()
        self.net = nn.Sequential(
            nn.Conv1d(in_channels, 16, kernel_size=5, padding=2, bias=False),
            nn.BatchNorm1d(16),
            nn.ReLU(inplace=True),
            nn.MaxPool1d(2),
            nn.Conv1d(16, 32, kernel_size=5, padding=2, bias=False),
            nn.BatchNorm1d(32),
            nn.ReLU(inplace=True),
            nn.MaxPool1d(2),
            nn.Conv1d(32, 32, kernel_size=3, padding=1, bias=False),
            nn.BatchNorm1d(32),
            nn.ReLU(inplace=True),
            nn.AdaptiveAvgPool1d(1),
        )
        self.drop = nn.Dropout(0.3)
        self.fc = nn.Linear(32, num_classes)

    def forward_features(self, x: torch.Tensor) -> torch.Tensor:
        return self.net(x).squeeze(-1)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        h = self.forward_features(x)
        h = self.drop(h)
        return self.fc(h)


def count_model_params(model: nn.Module) -> int:
    return int(sum(p.numel() for p in model.parameters()))


def estimate_cnn_macs(in_channels: int, seq_len: int, num_classes: int = 2) -> int:
    """Exact Conv1d + Linear MACs for TinyML1DCNN at input length seq_len."""
    t0 = int(seq_len)
    m1 = in_channels * 16 * 5 * t0
    t1 = t0 // 2
    m2 = 16 * 32 * 5 * t1
    t2 = t1 // 2
    m3 = 32 * 32 * 3 * t2
    m_fc = 32 * num_classes
    return int(m1 + m2 + m3 + m_fc)


class _SepBlock1d(nn.Module):
    def __init__(self, in_ch: int, out_ch: int, k: int, pool: bool) -> None:
        super().__init__()
        layers = [
            nn.Conv1d(in_ch, in_ch, kernel_size=k, padding=k // 2, groups=in_ch, bias=False),
            nn.Conv1d(in_ch, out_ch, kernel_size=1, bias=False),
            nn.BatchNorm1d(out_ch),
            nn.ReLU(inplace=True),
        ]
        if pool:
            layers.append(nn.MaxPool1d(2))
        self.block = nn.Sequential(*layers)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.block(x)


class TinyML1DSepCNN(nn.Module):
    """
    Depthwise-Separable 1D-CNN mirroring TinyML1DCNN depth/channels for fair CMSIS-NN comparison.
    """

    def __init__(self, in_channels: int = 3, num_classes: int = 2) -> None:
        super().__init__()
        self.net = nn.Sequential(
            _SepBlock1d(in_channels, 16, k=5, pool=True),
            _SepBlock1d(16, 32, k=5, pool=True),
            _SepBlock1d(32, 32, k=3, pool=False),
            nn.AdaptiveAvgPool1d(1),
        )
        self.drop = nn.Dropout(0.3)
        self.fc = nn.Linear(32, num_classes)

    def forward_features(self, x: torch.Tensor) -> torch.Tensor:
        return self.net(x).squeeze(-1)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        h = self.forward_features(x)
        h = self.drop(h)
        return self.fc(h)


def estimate_sepcnn_macs(in_channels: int, seq_len: int, num_classes: int = 2) -> int:
    """Exact Depthwise + Pointwise + Linear MACs for TinyML1DSepCNN."""
    t0 = int(seq_len)
    m1 = (in_channels * 5 + in_channels * 16) * t0
    t1 = t0 // 2
    m2 = (16 * 5 + 16 * 32) * t1
    t2 = t1 // 2
    m3 = (32 * 3 + 32 * 32) * t2
    m_fc = 32 * num_classes
    return int(m1 + m2 + m3 + m_fc)
