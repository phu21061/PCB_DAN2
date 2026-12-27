"""Session integrity, signal quality, and statistical distribution auditor for protocol v2 streams."""

from __future__ import annotations

from array import array
import csv
from dataclasses import asdict
import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .protocol import (
    CLIP_ABS_THRESHOLD_LSB,
    FLAG_EVENT_MARK,
    IMU_BATCH_PKT_BYTES,
    ImuBatchPacket,
    SessionMetaPacket,
    StopSummaryPacket,
)

DEFAULT_ACCEL_LSB_PER_G = 16384
DEFAULT_GYRO_LSB_PER_1000DPS = 65536
AXIS_NAMES = ("ax", "ay", "az", "gx", "gy", "gz")


def _sorted_quantile(sorted_vals: Sequence[float], q: float) -> float:
    """Linear-interpolation quantile for q in [0.0, 1.0] on a pre-sorted sequence."""
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_vals[0])
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo]) * (1.0 - frac) + float(sorted_vals[hi]) * frac


def compute_axis_statistics(
    axis_values: Dict[str, Sequence[int]],
    accel_lsb_per_g: int,
    gyro_lsb_per_1000dps: int,
) -> Dict[str, Dict[str, Any]]:
    """Compute per-axis min, max, mean, std, P99, P99.9, clipping, and physical units."""
    acc_scale = float(accel_lsb_per_g if accel_lsb_per_g > 0 else DEFAULT_ACCEL_LSB_PER_G)
    gyr_scale = (
        float(gyro_lsb_per_1000dps if gyro_lsb_per_1000dps > 0 else DEFAULT_GYRO_LSB_PER_1000DPS)
        / 1000.0
    )

    stats: Dict[str, Dict[str, Any]] = {}
    for axis in AXIS_NAMES:
        raw_seq = axis_values.get(axis, ())
        n = len(raw_seq)
        is_acc = axis.startswith("a")
        scale = acc_scale if is_acc else gyr_scale
        unit = "g" if is_acc else "dps"
        if n == 0:
            stats[axis] = {
                "count": 0,
                "unit": unit,
                "min": 0,
                "max": 0,
                "mean": 0.0,
                "std": 0.0,
                "p99": 0.0,
                "p99_9": 0.0,
                "abs_p99": 0.0,
                "abs_p99_9": 0.0,
                "abs_max": 0,
                "clipping_count": 0,
                "min_phys": 0.0,
                "max_phys": 0.0,
                "mean_phys": 0.0,
                "std_phys": 0.0,
                "abs_p99_phys": 0.0,
                "abs_p99_9_phys": 0.0,
                "abs_max_phys": 0.0,
            }
            continue

        total = 0.0
        min_v = 32767
        max_v = -32768
        clip_count = 0
        for v in raw_seq:
            iv = int(v)
            total += iv
            if iv < min_v:
                min_v = iv
            if iv > max_v:
                max_v = iv
            if abs(iv) >= CLIP_ABS_THRESHOLD_LSB:
                clip_count += 1

        mean_v = total / n
        sq_diff = 0.0
        for v in raw_seq:
            d = float(v) - mean_v
            sq_diff += d * d
        std_v = math.sqrt(sq_diff / n)

        sorted_raw = sorted(raw_seq)
        sorted_abs = sorted(abs(int(v)) for v in raw_seq)
        p99 = _sorted_quantile(sorted_raw, 0.99)
        p99_9 = _sorted_quantile(sorted_raw, 0.999)
        abs_p99 = _sorted_quantile(sorted_abs, 0.99)
        abs_p99_9 = _sorted_quantile(sorted_abs, 0.999)
        abs_max = int(sorted_abs[-1])
        dec = 4 if is_acc else 2

        stats[axis] = {
            "count": n,
            "unit": unit,
            "min": int(min_v),
            "max": int(max_v),
            "mean": round(mean_v, 3),
            "std": round(std_v, 3),
            "p99": round(p99, 2),
            "p99_9": round(p99_9, 2),
            "abs_p99": round(abs_p99, 2),
            "abs_p99_9": round(abs_p99_9, 2),
            "abs_max": abs_max,
            "clipping_count": clip_count,
            "min_phys": round(min_v / scale, dec),
            "max_phys": round(max_v / scale, dec),
            "mean_phys": round(mean_v / scale, dec),
            "std_phys": round(std_v / scale, dec),
            "abs_p99_phys": round(abs_p99 / scale, dec),
            "abs_p99_9_phys": round(abs_p99_9 / scale, dec),
            "abs_max_phys": round(abs_max / scale, dec),
        }
    return stats


def _summarize_range_utilization(
    axis_stats: Dict[str, Dict[str, Any]],
    accel_range_g: Optional[int],
    gyro_range_dps: Optional[int],
) -> Dict[str, Any]:
    acc_axes = [axis_stats[a] for a in ("ax", "ay", "az")]
    gyr_axes = [axis_stats[a] for a in ("gx", "gy", "gz")]
    max_acc_g = max((x["abs_max_phys"] for x in acc_axes), default=0.0)
    p999_acc_g = max((x["abs_p99_9_phys"] for x in acc_axes), default=0.0)
    max_gyr_dps = max((x["abs_max_phys"] for x in gyr_axes), default=0.0)
    p999_gyr_dps = max((x["abs_p99_9_phys"] for x in gyr_axes), default=0.0)
    acc_clip = sum(int(x["clipping_count"]) for x in acc_axes)
    gyr_clip = sum(int(x["clipping_count"]) for x in gyr_axes)

    return {
        "accel_range_g": accel_range_g,
        "gyro_range_dps": gyro_range_dps,
        "max_abs_acc_g": max_acc_g,
        "p99_9_abs_acc_g": p999_acc_g,
        "acc_utilization_pct": round((max_acc_g / accel_range_g) * 100.0, 2)
        if accel_range_g
        else None,
        "acc_clipping_total": acc_clip,
        "max_abs_gyr_dps": max_gyr_dps,
        "p99_9_abs_gyr_dps": p999_gyr_dps,
        "gyr_utilization_pct": round((max_gyr_dps / gyro_range_dps) * 100.0, 2)
        if gyro_range_dps
        else None,
        "gyr_clipping_total": gyr_clip,
    }


def analyze_csv_file(csv_path: Path, meta_path: Optional[Path] = None) -> Dict[str, Any]:
    """Audit an existing recorded CSV (+ optional _meta.json) for integrity and per-axis stats."""
    csv_path = Path(csv_path)
    if meta_path is None:
        candidate = csv_path.with_name(f"{csv_path.stem}_meta.json")
        if candidate.exists():
            meta_path = candidate

    meta_payload: Dict[str, Any] = {}
    if meta_path is not None and meta_path.exists():
        meta_payload = json.loads(meta_path.read_text(encoding="utf-8"))

    s_meta = meta_payload.get("session_meta") or {}
    accel_range_g = int(
        meta_payload.get("imu_acc_range_g") or s_meta.get("accel_range_g") or 2
    )
    gyro_range_dps = int(
        meta_payload.get("imu_gyr_range_dps") or s_meta.get("gyro_range_dps") or 500
    )
    odr_cfg_hz = int(meta_payload.get("odr_hz") or s_meta.get("odr_hz") or 200)
    accel_lsb = int(
        meta_payload.get("accel_lsb_per_g")
        or s_meta.get("accel_lsb_per_g")
        or DEFAULT_ACCEL_LSB_PER_G
    )
    gyro_lsb_1000 = int(
        meta_payload.get("gyro_lsb_per_1000dps")
        or s_meta.get("gyro_lsb_per_1000dps")
        or DEFAULT_GYRO_LSB_PER_1000DPS
    )

    cols = {axis: array("h") for axis in AXIS_NAMES}
    seen_indices: set[int] = set()
    prev_idx: Optional[int] = None
    missing = 0
    duplicates = 0
    out_of_order = 0
    ts_valid_count = 0
    ts_invalid_count = 0
    ts_backward = 0
    first_ts_idx: Optional[int] = None
    first_ts_us: Optional[int] = None
    last_ts_idx: Optional[int] = None
    last_ts_us: Optional[int] = None
    prev_ts_us: Optional[int] = None
    samples = 0

    with csv_path.open("r", newline="", encoding="utf-8") as fp:
        reader = csv.DictReader(fp)
        for row in reader:
            samples += 1
            s_idx = int(row["sample_index"])
            ts_us = int(row["timestamp_us"])
            ts_ok = int(row["timestamp_valid"]) != 0

            if s_idx in seen_indices:
                duplicates += 1
            else:
                seen_indices.add(s_idx)

            if prev_idx is not None:
                if s_idx <= prev_idx:
                    out_of_order += 1
                elif s_idx > prev_idx + 1:
                    missing += s_idx - prev_idx - 1
            prev_idx = s_idx

            if ts_ok:
                ts_valid_count += 1
                if first_ts_us is None:
                    first_ts_us = ts_us
                    first_ts_idx = s_idx
                if prev_ts_us is not None and ts_us < prev_ts_us:
                    ts_backward += 1
                prev_ts_us = ts_us
                last_ts_us = ts_us
                last_ts_idx = s_idx
            else:
                ts_invalid_count += 1

            for axis in AXIS_NAMES:
                cols[axis].append(int(row[axis]))

    odr_meas_hz: Optional[float] = None
    if (
        first_ts_us is not None
        and last_ts_us is not None
        and first_ts_idx is not None
        and last_ts_idx is not None
        and last_ts_us > first_ts_us
        and last_ts_idx > first_ts_idx
    ):
        odr_meas_hz = round(
            (last_ts_idx - first_ts_idx) / ((last_ts_us - first_ts_us) / 1_000_000.0),
            3,
        )

    axis_stats = compute_axis_statistics(cols, accel_lsb, gyro_lsb_1000)
    ts_invalid_pct = round((ts_invalid_count / samples) * 100.0, 4) if samples > 0 else 0.0

    return {
        "csv_path": str(csv_path),
        "stem": meta_payload.get("stem") or csv_path.stem,
        "session_type": meta_payload.get("session_type"),
        "intended_label": meta_payload.get("intended_label")
        or meta_payload.get("requested_label"),
        "verified_label": meta_payload.get("verified_label"),
        "video_verified": meta_payload.get("video_verified"),
        "step_count_gt": meta_payload.get("step_count_gt"),
        "signal_quality": meta_payload.get("signal_quality")
        or meta_payload.get("quality_status"),
        "usable_for": meta_payload.get("usable_for"),
        "imu_config": {
            "imu_acc_range_g": accel_range_g,
            "imu_gyr_range_dps": gyro_range_dps,
            "odr_hz": odr_cfg_hz,
            "accel_lsb_per_g": accel_lsb,
            "gyro_lsb_per_1000dps": gyro_lsb_1000,
        },
        "samples_total": samples,
        "unique_samples": len(seen_indices),
        "missing_sample_count": missing,
        "duplicate_sample_count": duplicates,
        "out_of_order_sample_count": out_of_order,
        "timestamp_valid_samples": ts_valid_count,
        "timestamp_invalid_samples": ts_invalid_count,
        "timestamp_invalid_pct": ts_invalid_pct,
        "timestamp_backward_jumps": ts_backward,
        "odr_sensortime_hz": odr_meas_hz,
        "axes": axis_stats,
        "range_assessment": _summarize_range_utilization(
            axis_stats, accel_range_g, gyro_range_dps
        ),
    }


class SessionQualityAuditor:
    """Tracks packet/sample continuity, timestamps, clipping, throughput, and MCU comparison."""

    def __init__(
        self,
        expected_session_id: Optional[int] = None,
        accel_lsb_per_g: int = DEFAULT_ACCEL_LSB_PER_G,
        gyro_lsb_per_1000dps: int = DEFAULT_GYRO_LSB_PER_1000DPS,
    ) -> None:
        self.expected_session_id = expected_session_id
        self.accel_lsb_per_g = accel_lsb_per_g
        self.gyro_lsb_per_1000dps = gyro_lsb_per_1000dps
        self.accel_range_g: Optional[int] = None
        self.gyro_range_dps: Optional[int] = None
        self.odr_hz: Optional[int] = None

        self.packets_received = 0
        self.raw_bytes_received = 0
        self.samples_received = 0
        self.wrong_session_packets = 0
        self.tail_packets = 0
        self.fifo_overflow_packets = 0
        self.event_mark_packets = 0
        self.max_reported_dropped_batches = 0

        self._prev_seq: Optional[int] = None
        self._seen_seqs: set[int] = set()
        self.missing_seq_count = 0
        self.duplicate_seq_count = 0
        self.out_of_order_seq_count = 0

        self._prev_sample_index: Optional[int] = None
        self._seen_sample_indices: set[int] = set()
        self.missing_sample_count = 0
        self.duplicate_sample_count = 0
        self.out_of_order_sample_count = 0

        self.timestamp_valid_samples = 0
        self.timestamp_invalid_samples = 0
        self.timestamp_backward_jumps = 0
        self._prev_t0_us: Optional[int] = None

        self.acc_clipping_samples = 0
        self.gyr_clipping_samples = 0

        self.min_ax = 32767
        self.max_ax = -32768
        self.min_ay = 32767
        self.max_ay = -32768
        self.min_az = 32767
        self.max_az = -32768
        self._acc_mag_lsb_sum = 0.0
        self._gyr_mag_lsb_sum = 0.0
        self._acc_mag_lsb_max = 0.0
        self._gyr_mag_lsb_max = 0.0

        self._axis_raw: Dict[str, array] = {axis: array("h") for axis in AXIS_NAMES}

        self.first_sample_index: Optional[int] = None
        self.last_sample_index: Optional[int] = None
        self.first_t0_us: Optional[int] = None
        self.last_t0_us: Optional[int] = None
        self.first_t0_sample_index: Optional[int] = None
        self.last_t0_sample_index: Optional[int] = None

    def apply_session_meta(self, meta: Optional[SessionMetaPacket]) -> None:
        if meta is None:
            return
        if meta.accel_lsb_per_g > 0:
            self.accel_lsb_per_g = int(meta.accel_lsb_per_g)
        if meta.gyro_lsb_per_1000dps > 0:
            self.gyro_lsb_per_1000dps = int(meta.gyro_lsb_per_1000dps)
        if meta.accel_range_g > 0:
            self.accel_range_g = int(meta.accel_range_g)
        if meta.gyro_range_dps > 0:
            self.gyro_range_dps = int(meta.gyro_range_dps)
        if meta.odr_hz > 0:
            self.odr_hz = int(meta.odr_hz)

    def observe_packet(self, pkt: ImuBatchPacket) -> None:
        self.packets_received += 1
        self.raw_bytes_received += IMU_BATCH_PKT_BYTES
        if self.expected_session_id is not None and pkt.session_id != self.expected_session_id:
            self.wrong_session_packets += 1
        if pkt.is_tail_last:
            self.tail_packets += 1
        if pkt.fifo_overflow:
            self.fifo_overflow_packets += 1
        if (pkt.flags & FLAG_EVENT_MARK) != 0:
            self.event_mark_packets += 1
        if pkt.dropped_batches > self.max_reported_dropped_batches:
            self.max_reported_dropped_batches = pkt.dropped_batches

        if pkt.seq_num in self._seen_seqs:
            self.duplicate_seq_count += 1
        else:
            self._seen_seqs.add(pkt.seq_num)

        if self._prev_seq is not None:
            if pkt.seq_num < self._prev_seq:
                self.out_of_order_seq_count += 1
            elif pkt.seq_num > self._prev_seq + 1:
                self.missing_seq_count += pkt.seq_num - self._prev_seq - 1
        self._prev_seq = pkt.seq_num

        if pkt.timestamp_valid:
            if self.first_t0_us is None:
                self.first_t0_us = pkt.t0_us
                self.first_t0_sample_index = pkt.first_sample_index
            if self._prev_t0_us is not None and pkt.t0_us < self._prev_t0_us:
                self.timestamp_backward_jumps += 1
            self._prev_t0_us = pkt.t0_us
            self.last_t0_us = pkt.t0_us
            self.last_t0_sample_index = pkt.first_sample_index

        for i, (ax, ay, az, gx, gy, gz) in enumerate(pkt.samples):
            s_idx = pkt.first_sample_index + i
            self.samples_received += 1
            if self.first_sample_index is None:
                self.first_sample_index = s_idx
            self.last_sample_index = s_idx

            if s_idx in self._seen_sample_indices:
                self.duplicate_sample_count += 1
            else:
                self._seen_sample_indices.add(s_idx)

            if self._prev_sample_index is not None:
                if s_idx <= self._prev_sample_index:
                    self.out_of_order_sample_count += 1
                elif s_idx > self._prev_sample_index + 1:
                    self.missing_sample_count += s_idx - self._prev_sample_index - 1
            self._prev_sample_index = s_idx

            if pkt.timestamp_valid:
                self.timestamp_valid_samples += 1
            else:
                self.timestamp_invalid_samples += 1

            if (
                abs(ax) >= CLIP_ABS_THRESHOLD_LSB
                or abs(ay) >= CLIP_ABS_THRESHOLD_LSB
                or abs(az) >= CLIP_ABS_THRESHOLD_LSB
            ):
                self.acc_clipping_samples += 1
            if (
                abs(gx) >= CLIP_ABS_THRESHOLD_LSB
                or abs(gy) >= CLIP_ABS_THRESHOLD_LSB
                or abs(gz) >= CLIP_ABS_THRESHOLD_LSB
            ):
                self.gyr_clipping_samples += 1

            self.min_ax = min(self.min_ax, ax)
            self.max_ax = max(self.max_ax, ax)
            self.min_ay = min(self.min_ay, ay)
            self.max_ay = max(self.max_ay, ay)
            self.min_az = min(self.min_az, az)
            self.max_az = max(self.max_az, az)

            self._axis_raw["ax"].append(ax)
            self._axis_raw["ay"].append(ay)
            self._axis_raw["az"].append(az)
            self._axis_raw["gx"].append(gx)
            self._axis_raw["gy"].append(gy)
            self._axis_raw["gz"].append(gz)

            amag_lsb = math.sqrt(ax * ax + ay * ay + az * az)
            gmag_lsb = math.sqrt(gx * gx + gy * gy + gz * gz)
            self._acc_mag_lsb_sum += amag_lsb
            self._gyr_mag_lsb_sum += gmag_lsb
            self._acc_mag_lsb_max = max(self._acc_mag_lsb_max, amag_lsb)
            self._gyr_mag_lsb_max = max(self._gyr_mag_lsb_max, gmag_lsb)

    def build_report(
        self,
        wall_elapsed_s: float,
        mtu_size: Optional[int],
        direct_packets: int,
        fragmented_packets: int,
        reassembly_errors: int,
        session_meta: Optional[SessionMetaPacket] = None,
        stop_summary: Optional[StopSummaryPacket] = None,
    ) -> Dict:
        self.apply_session_meta(session_meta)

        acc_lsb = float(self.accel_lsb_per_g if self.accel_lsb_per_g > 0 else DEFAULT_ACCEL_LSB_PER_G)
        gyr_lsb_dps = (
            float(
                self.gyro_lsb_per_1000dps
                if self.gyro_lsb_per_1000dps > 0
                else DEFAULT_GYRO_LSB_PER_1000DPS
            )
            / 1000.0
        )

        unique_samples = len(self._seen_sample_indices)
        elapsed_s = max(wall_elapsed_s, 1e-6)
        pc_samples_per_s = self.samples_received / elapsed_s
        pc_packets_per_s = self.packets_received / elapsed_s
        pc_bytes_per_s = self.raw_bytes_received / elapsed_s

        mcu_total_samples = (
            stop_summary.total_samples_generated if stop_summary is not None else None
        )
        mcu_vs_pc_diff = (
            (mcu_total_samples - unique_samples)
            if mcu_total_samples is not None
            else None
        )

        odr_sensortime_hz: Optional[float] = None
        if (
            self.first_t0_us is not None
            and self.last_t0_us is not None
            and self.first_t0_sample_index is not None
            and self.last_t0_sample_index is not None
            and self.last_t0_us > self.first_t0_us
            and self.last_t0_sample_index > self.first_t0_sample_index
        ):
            odr_sensortime_hz = round(
                (self.last_t0_sample_index - self.first_t0_sample_index)
                / ((self.last_t0_us - self.first_t0_us) / 1_000_000.0),
                3,
            )

        axis_stats = compute_axis_statistics(
            self._axis_raw,
            accel_lsb_per_g=int(acc_lsb),
            gyro_lsb_per_1000dps=self.gyro_lsb_per_1000dps,
        )
        range_assessment = _summarize_range_utilization(
            axis_stats,
            self.accel_range_g,
            self.gyro_range_dps,
        )
        ts_invalid_pct = (
            round((self.timestamp_invalid_samples / self.samples_received) * 100.0, 4)
            if self.samples_received > 0
            else 0.0
        )

        return {
            "expected_session_id": self.expected_session_id,
            "pc_mtu_size": mtu_size,
            "mcu_effective_mtu": session_meta.effective_mtu if session_meta else None,
            "imu_config": {
                "imu_acc_range_g": self.accel_range_g,
                "imu_gyr_range_dps": self.gyro_range_dps,
                "odr_hz": self.odr_hz,
                "accel_lsb_per_g": self.accel_lsb_per_g,
                "gyro_lsb_per_1000dps": self.gyro_lsb_per_1000dps,
            },
            "wall_elapsed_s": round(wall_elapsed_s, 3),
            "packets_received": self.packets_received,
            "direct_packets": direct_packets,
            "fragmented_packets": fragmented_packets,
            "reassembly_errors": reassembly_errors,
            "samples_received": self.samples_received,
            "unique_samples_received": unique_samples,
            "wrong_session_packets": self.wrong_session_packets,
            "missing_seq_count": self.missing_seq_count,
            "duplicate_seq_count": self.duplicate_seq_count,
            "out_of_order_seq_count": self.out_of_order_seq_count,
            "missing_sample_count": self.missing_sample_count,
            "duplicate_sample_count": self.duplicate_sample_count,
            "out_of_order_sample_count": self.out_of_order_sample_count,
            "timestamp_valid_samples": self.timestamp_valid_samples,
            "timestamp_invalid_samples": self.timestamp_invalid_samples,
            "timestamp_invalid_pct": ts_invalid_pct,
            "timestamp_backward_jumps": self.timestamp_backward_jumps,
            "acc_clipping_samples": self.acc_clipping_samples,
            "gyr_clipping_samples": self.gyr_clipping_samples,
            "tail_packets": self.tail_packets,
            "fifo_overflow_packets": self.fifo_overflow_packets,
            "max_reported_dropped_batches": self.max_reported_dropped_batches,
            "throughput_packets_per_s": round(pc_packets_per_s, 2),
            "throughput_samples_per_s": round(pc_samples_per_s, 2),
            "throughput_bytes_per_s": round(pc_bytes_per_s, 2),
            "odr_sensortime_hz": odr_sensortime_hz,
            "signal_summary": {
                "acc_mag_mean_g": round(
                    (self._acc_mag_lsb_sum / max(self.samples_received, 1)) / acc_lsb,
                    4,
                ),
                "acc_mag_max_g": round(self._acc_mag_lsb_max / acc_lsb, 4),
                "gyr_mag_mean_dps": round(
                    (self._gyr_mag_lsb_sum / max(self.samples_received, 1)) / gyr_lsb_dps,
                    2,
                ),
                "gyr_mag_max_dps": round(self._gyr_mag_lsb_max / gyr_lsb_dps, 2),
            },
            "axis_stats": axis_stats,
            "range_assessment": range_assessment,
            "mcu_stop_summary": asdict(stop_summary) if stop_summary is not None else None,
            "mcu_minus_pc_unique_samples": mcu_vs_pc_diff,
        }
