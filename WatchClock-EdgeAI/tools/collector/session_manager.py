"""Single-session collector orchestrator with separated BLE RX, disk writer thread, and UI telemetry."""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime
from dataclasses import dataclass
from enum import Enum
import json
from pathlib import Path
import queue
import re
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from .ble_client import GattDiscoveryResult, WatchClockBleClient
from .protocol import ImuBatchPacket, LabelId, SessionMetaPacket, StopSummaryPacket
from .quality_auditor import SessionQualityAuditor
from .stream_writer import SessionStreamWriter

_SAFE_PARTICIPANT_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_SAFE_STEM_RE = re.compile(r"^[A-Za-z0-9_.-]{1,96}$")

CHART_DECIMATE_STRIDE = 8  # 200 Hz -> 25 Hz UI chart refresh
VALID_SESSION_TYPES = ("TEST", "PILOT", "DATASET")
INVALID_FOOT_STRIKE_LABELS = ("UNVERIFIED", "UNCERTAIN", "INVALID_SEGMENT")


class CollectorState(str, Enum):
    IDLE = "IDLE"
    COUNTDOWN = "COUNTDOWN"
    RECORDING = "RECORDING"
    STOPPING = "STOPPING"


@dataclass
class SessionConfig:
    participant_id: str = "P01"
    trial_id: Optional[int] = None
    session_type: str = "PILOT"
    label_id: int = int(LabelId.HEEL_STRIKE)
    verified_label: str = "UNVERIFIED"
    video_verified: bool = False
    step_count_gt: Optional[int] = None
    fall_event: bool = False
    fall_verified: bool = False
    speed_kmh: Optional[float] = None
    environment: str = "Indoor Lab"
    wrist_side: str = "left_dorsal"
    duration_s: float = 60.0
    countdown_s: int = 5
    notes: str = ""


def _label_name(label_id: int) -> str:
    try:
        return LabelId(label_id).name
    except ValueError:
        return f"LABEL_{label_id}"


def _sanitize_token(text: str, default: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", text.strip()).strip("_")
    return cleaned[:32] if cleaned else default


def normalize_session_type(value: Optional[str]) -> str:
    norm = (value or "PILOT").strip().upper()
    if norm not in VALID_SESSION_TYPES:
        raise ValueError(f"session_type must be one of {VALID_SESSION_TYPES}")
    return norm


def normalize_verified_label(value: Optional[str]) -> str:
    norm = (value or "UNVERIFIED").strip().upper()
    return norm if norm else "UNVERIFIED"


def compute_usable_for(
    signal_ok: bool,
    verified_label: str,
    video_verified: bool,
    step_count_gt: Optional[int],
    fall_verified: bool,
) -> Dict[str, bool]:
    """Gate usability independently per ML/DSP task while keeping signal quality strict."""
    if not signal_ok:
        return {
            "foot_strike": False,
            "step_counter": False,
            "fall_detection": False,
        }

    norm_verified = normalize_verified_label(verified_label)
    foot_strike_ok = bool(video_verified) and norm_verified not in INVALID_FOOT_STRIKE_LABELS
    step_counter_ok = step_count_gt is not None and int(step_count_gt) >= 0
    fall_detection_ok = bool(video_verified) or bool(fall_verified)
    return {
        "foot_strike": foot_strike_ok,
        "step_counter": step_counter_ok,
        "fall_detection": fall_detection_ok,
    }


def assess_session_quality(
    report: Dict[str, Any],
    stop_summary: Optional[StopSummaryPacket],
    disconnected_unexpectedly: bool,
    stopped_early: bool,
) -> Tuple[str, bool, List[str]]:
    reasons: List[str] = []
    if disconnected_unexpectedly:
        reasons.append("BLE_DISCONNECTED_UNEXPECTEDLY")
    if stopped_early:
        reasons.append("STOPPED_EARLY")
    if report.get("samples_received", 0) == 0:
        reasons.append("NO_SAMPLES_RECEIVED")
    if report.get("missing_sample_count", 0) > 0:
        reasons.append(f"MISSING_SAMPLES:{report['missing_sample_count']}")
    if report.get("duplicate_sample_count", 0) > 0:
        reasons.append(f"DUPLICATE_SAMPLES:{report['duplicate_sample_count']}")
    if report.get("out_of_order_sample_count", 0) > 0:
        reasons.append(f"OUT_OF_ORDER_SAMPLES:{report['out_of_order_sample_count']}")
    if report.get("reassembly_errors", 0) > 0:
        reasons.append(f"REASSEMBLY_ERRORS:{report['reassembly_errors']}")
    mcu_diff = report.get("mcu_minus_pc_unique_samples")
    if mcu_diff is not None and mcu_diff != 0:
        reasons.append(f"MCU_PC_MISMATCH:{mcu_diff}")
    if stop_summary is not None:
        if stop_summary.fifo_overflow_count > 0:
            reasons.append(f"FIFO_OVERFLOW:{stop_summary.fifo_overflow_count}")
        if stop_summary.i2c_error_count > 0:
            reasons.append(f"I2C_ERROR:{stop_summary.i2c_error_count}")
        if stop_summary.total_dropped_batches > 0:
            reasons.append(f"RING_DROPPED_BATCHES:{stop_summary.total_dropped_batches}")
    if report.get("timestamp_invalid_samples", 0) > 0:
        reasons.append(f"TIMESTAMP_INVALID:{report['timestamp_invalid_samples']}")
    if report.get("acc_clipping_samples", 0) > 0 or report.get("gyr_clipping_samples", 0) > 0:
        reasons.append(
            f"CLIPPING:acc={report.get('acc_clipping_samples', 0)},gyr={report.get('gyr_clipping_samples', 0)}"
        )

    if reasons:
        return "ERROR", False, reasons
    return "PASS", True, []


class CollectorSessionManager:
    """Thread-safe / async-safe coordinator ensuring single active recording and crash-resilient saving."""

    def __init__(
        self,
        data_dir: Path,
        client_factory: Optional[Callable[[], WatchClockBleClient]] = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._client_factory = client_factory or (lambda: WatchClockBleClient())

        self._op_lock = asyncio.Lock()
        self.ble_client: WatchClockBleClient = self._client_factory()
        self.last_gatt: Optional[GattDiscoveryResult] = None
        self.last_status_text: Optional[str] = None
        self.last_error: Optional[str] = None
        self._last_imu_config: Optional[Dict[str, Any]] = None

        self.state: CollectorState = CollectorState.IDLE
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        self._active_config: Optional[SessionConfig] = None
        self._active_trial_id: int = 0
        self._active_session_id: int = 0
        self._active_stem: str = ""
        self._active_session_dir: Optional[Path] = None
        self._active_meta: Optional[SessionMetaPacket] = None
        self._auditor: Optional[SessionQualityAuditor] = None
        self._writer: Optional[SessionStreamWriter] = None
        self._write_queue: Optional[queue.Queue] = None
        self._writer_thread: Optional[threading.Thread] = None
        self._accepting_packets: bool = False
        self._writer_error: Optional[str] = None

        self._countdown_remaining_s: float = 0.0
        self._record_start_mono: float = 0.0
        self._countdown_task: Optional[asyncio.Task] = None
        self._auto_stop_task: Optional[asyncio.Task] = None
        self._cancel_requested: bool = False
        self._disconnected_mid_session: bool = False
        self._marks_count: int = 0

        self._chart_sample_counter: int = 0
        self._chart_pending: Deque[List[int]] = deque(maxlen=256)
        self._last_completed_session: Optional[Dict[str, Any]] = None
        self._next_trial_id: int = self._compute_next_trial_id()

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def _compute_next_trial_id(self) -> int:
        max_id = 0
        for meta_file in self.data_dir.glob("**/*_meta.json"):
            try:
                payload = json.loads(meta_file.read_text(encoding="utf-8"))
                tid = int(payload.get("trial_id", 0) or 0)
                if tid > max_id:
                    max_id = tid
            except Exception:
                continue
        return max_id + 1

    async def scan(self, timeout_s: float = 4.0) -> List[Dict[str, Any]]:
        if self.state != CollectorState.IDLE:
            raise RuntimeError("Cannot scan while a session is active")
        self.last_error = None
        return await WatchClockBleClient.scan_devices(timeout_s=timeout_s)

    async def connect(
        self,
        address: Optional[str] = None,
        device_name: str = "watch_clock_bringup",
    ) -> Dict[str, Any]:
        async with self._op_lock:
            if self.state != CollectorState.IDLE:
                raise RuntimeError("Cannot change BLE connection while a session is active")
            self.last_error = None
            if self.ble_client.is_connected:
                await self.ble_client.disconnect()

            self.ble_client = self._client_factory()
            self.ble_client.device_name = device_name
            self.ble_client.target_address = address
            gatt = await self.ble_client.scan_and_connect(
                timeout_s=12.0,
                on_disconnect=self._on_ble_disconnect_callback,
            )
            if not (gatt.has_stream and gatt.has_ctrl):
                await self.ble_client.disconnect()
                raise RuntimeError(
                    "Connected device does not expose protocol v2 STREAM/CTRL characteristics"
                )
            self.last_gatt = gatt
            try:
                self.last_status_text = await self.ble_client.read_status_text()
            except Exception:
                self.last_status_text = None
            await self.ble_client.subscribe_stream_and_ctrl(self._on_ble_batch)
            return self.get_snapshot()

    async def disconnect(self) -> Dict[str, Any]:
        async with self._op_lock:
            if self.state == CollectorState.COUNTDOWN:
                self._cancel_requested = True
                if self._countdown_task is not None:
                    self._countdown_task.cancel()
            elif self.state == CollectorState.RECORDING:
                await self._finalize_session_locked(
                    disconnected_unexpectedly=False,
                    stopped_early=True,
                    reason_override=None,
                )
            await self.ble_client.disconnect()
            self.last_gatt = None
            self.last_status_text = None
            return self.get_snapshot()

    async def start_session(self, cfg: SessionConfig) -> Dict[str, Any]:
        async with self._op_lock:
            if self.state != CollectorState.IDLE:
                raise RuntimeError(f"Another session is already {self.state.value}")
            if not self.ble_client.is_connected:
                raise RuntimeError("BLE device is not connected")

            participant = _sanitize_token(cfg.participant_id, "P01")
            if not _SAFE_PARTICIPANT_RE.match(participant):
                raise ValueError("Invalid participant_id")
            cfg.session_type = normalize_session_type(cfg.session_type)
            cfg.verified_label = normalize_verified_label(cfg.verified_label)
            if cfg.step_count_gt is not None and int(cfg.step_count_gt) < 0:
                raise ValueError("step_count_gt must be >= 0")

            trial_id = cfg.trial_id if (cfg.trial_id and cfg.trial_id > 0) else self._next_trial_id
            if trial_id >= self._next_trial_id:
                self._next_trial_id = trial_id + 1

            cfg.participant_id = participant
            cfg.trial_id = trial_id
            cfg.countdown_s = max(0, min(int(cfg.countdown_s), 30))
            cfg.duration_s = max(0.0, float(cfg.duration_s))

            self.last_error = None
            self._cancel_requested = False
            self._disconnected_mid_session = False
            self._active_config = cfg
            self._active_trial_id = trial_id
            self._active_session_id = ((trial_id - 1) % 65535) + 1
            self._marks_count = 0
            self._chart_pending.clear()
            self._chart_sample_counter = 0

            if cfg.countdown_s > 0:
                self.state = CollectorState.COUNTDOWN
                self._countdown_remaining_s = float(cfg.countdown_s)
                self._countdown_task = asyncio.create_task(self._run_countdown_and_begin())
            else:
                await self._begin_recording_locked()
            return self.get_snapshot()

    async def _run_countdown_and_begin(self) -> None:
        try:
            while self._countdown_remaining_s > 0.0:
                await asyncio.sleep(0.2)
                if self._cancel_requested:
                    return
                if not self.ble_client.is_connected:
                    async with self._op_lock:
                        self.state = CollectorState.IDLE
                        self.last_error = "BLE disconnected during countdown"
                        self._countdown_remaining_s = 0.0
                    return
                self._countdown_remaining_s = max(0.0, self._countdown_remaining_s - 0.2)

            async with self._op_lock:
                if self._cancel_requested or self.state != CollectorState.COUNTDOWN:
                    return
                await self._begin_recording_locked()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            async with self._op_lock:
                self.state = CollectorState.IDLE
                self.last_error = f"Failed to start recording: {exc}"
                self._countdown_remaining_s = 0.0

    def _build_metadata_dict(
        self,
        cfg: SessionConfig,
        meta: Optional[SessionMetaPacket],
        elapsed_s: float,
        stop_ack_status: Optional[int],
        signal_quality: str,
        signal_ok: bool,
        reasons: List[str],
        report: Dict[str, Any],
    ) -> Dict[str, Any]:
        intended = _label_name(cfg.label_id)
        imu_acc_g = int(meta.accel_range_g) if meta and meta.accel_range_g > 0 else None
        imu_gyr_dps = int(meta.gyro_range_dps) if meta and meta.gyro_range_dps > 0 else None
        odr_hz = int(meta.odr_hz) if meta and meta.odr_hz > 0 else 200
        usable_for = compute_usable_for(
            signal_ok=signal_ok,
            verified_label=cfg.verified_label,
            video_verified=cfg.video_verified,
            step_count_gt=cfg.step_count_gt,
            fall_verified=cfg.fall_verified,
        )
        return {
            "schema_version": 2,
            "stem": self._active_stem,
            "created_at_iso": datetime.now().isoformat(timespec="seconds"),
            "participant_id": cfg.participant_id,
            "trial_id": self._active_trial_id,
            "session_id": self._active_session_id,
            "session_type": cfg.session_type,
            "imu_acc_range_g": imu_acc_g,
            "imu_gyr_range_dps": imu_gyr_dps,
            "odr_hz": odr_hz,
            "accel_lsb_per_g": int(meta.accel_lsb_per_g) if meta else None,
            "gyro_lsb_per_1000dps": int(meta.gyro_lsb_per_1000dps) if meta else None,
            "intended_label": intended,
            "requested_label": intended,
            "label_id": cfg.label_id,
            "verified_label": normalize_verified_label(cfg.verified_label),
            "video_verified": bool(cfg.video_verified),
            "step_count_gt": cfg.step_count_gt,
            "fall_event": bool(cfg.fall_event),
            "fall_verified": bool(cfg.fall_verified),
            "speed_kmh": cfg.speed_kmh,
            "environment": cfg.environment,
            "wrist_side": cfg.wrist_side,
            "duration_target_s": cfg.duration_s,
            "actual_elapsed_s": round(elapsed_s, 3),
            "notes": cfg.notes,
            "marks_count": self._marks_count,
            "stop_ack_status": stop_ack_status,
            "signal_quality": signal_quality,
            "signal_ok": signal_ok,
            "quality_status": signal_quality,
            "usable_for": usable_for,
            "usable_for_training": any(usable_for.values()),
            "error_reasons": reasons,
            "samples_received": report.get("samples_received", 0),
            "missing_sample_count": report.get("missing_sample_count", 0),
            "duplicate_sample_count": report.get("duplicate_sample_count", 0),
            "out_of_order_sample_count": report.get("out_of_order_sample_count", 0),
            "timestamp_invalid_samples": report.get("timestamp_invalid_samples", 0),
            "timestamp_invalid_pct": report.get("timestamp_invalid_pct", 0.0),
            "acc_clipping_samples": report.get("acc_clipping_samples", 0),
            "gyr_clipping_samples": report.get("gyr_clipping_samples", 0),
            "odr_sensortime_hz": report.get("odr_sensortime_hz"),
        }

    async def _begin_recording_locked(self) -> None:
        assert self._active_config is not None
        if not self.ble_client.is_connected:
            self.state = CollectorState.IDLE
            raise RuntimeError("BLE disconnected before START_SESSION")

        cfg = self._active_config
        ts_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        label_slug = _label_name(cfg.label_id).lower()
        base_stem = f"T{self._active_trial_id:03d}_{ts_str}_{label_slug}"

        participant_dir = self.data_dir / cfg.participant_id
        session_dir = participant_dir / base_stem
        suffix = 2
        while session_dir.exists():
            stem_candidate = f"{base_stem}_{suffix}"
            session_dir = participant_dir / stem_candidate
            suffix += 1
        stem = session_dir.name

        self._active_stem = stem
        self._active_session_dir = session_dir
        self._auditor = SessionQualityAuditor(expected_session_id=self._active_session_id)
        self._writer = SessionStreamWriter(out_dir=session_dir, stem=stem, odr_hz=200)
        self._write_queue = queue.Queue()
        self._writer_error = None
        self._accepting_packets = True
        self._writer_thread = threading.Thread(
            target=self._writer_loop,
            args=(self._writer, self._write_queue),
            name="collector_disk_writer",
            daemon=True,
        )
        self._writer_thread.start()

        self.ble_client.set_batch_callback(self._on_ble_batch)
        try:
            _ack, meta = await self.ble_client.start_session(
                session_id=self._active_session_id,
                label_id=cfg.label_id,
            )
        except Exception:
            self._accepting_packets = False
            await self._drain_writer_thread()
            if self._writer is not None:
                self._writer.close()
                self._writer = None
            self.state = CollectorState.IDLE
            raise

        self._active_meta = meta
        self._auditor.apply_session_meta(meta)
        self._writer.set_odr_hz(meta.odr_hz)
        self._last_imu_config = {
            "acc_range_g": int(meta.accel_range_g),
            "gyr_range_dps": int(meta.gyro_range_dps),
            "odr_hz": int(meta.odr_hz),
            "accel_lsb_per_g": int(meta.accel_lsb_per_g),
            "gyro_lsb_per_1000dps": int(meta.gyro_lsb_per_1000dps),
        }

        # Write initial metadata immediately so interrupted / Ctrl+C sessions remain discoverable.
        initial_meta = self._build_metadata_dict(
            cfg=cfg,
            meta=meta,
            elapsed_s=0.0,
            stop_ack_status=None,
            signal_quality="IN_PROGRESS",
            signal_ok=False,
            reasons=["RECORDING_IN_PROGRESS"],
            report={},
        )
        self._writer.write_metadata(meta, None, initial_meta)

        self._record_start_mono = time.monotonic()
        self._countdown_remaining_s = 0.0
        self.state = CollectorState.RECORDING

        if cfg.duration_s > 0.0:
            self._auto_stop_task = asyncio.create_task(self._run_auto_stop(cfg.duration_s))

    async def _run_auto_stop(self, duration_s: float) -> None:
        try:
            await asyncio.sleep(duration_s)
            async with self._op_lock:
                if self.state == CollectorState.RECORDING:
                    await self._finalize_session_locked(
                        disconnected_unexpectedly=False,
                        stopped_early=False,
                        reason_override=None,
                    )
        except asyncio.CancelledError:
            return

    def _writer_loop(
        self,
        writer: SessionStreamWriter,
        wq: queue.Queue,
    ) -> None:
        while True:
            item = wq.get()
            if item is None:
                break
            raw_bytes, pkt = item
            try:
                writer.write_packet(raw_bytes, pkt)
            except Exception as exc:
                self._writer_error = str(exc)

    async def _drain_writer_thread(self) -> None:
        if self._write_queue is not None:
            self._write_queue.put(None)
        if self._writer_thread is not None:
            await asyncio.to_thread(self._writer_thread.join, 5.0)
            self._writer_thread = None
        self._write_queue = None

    def _on_ble_batch(self, raw_bytes: bytes, pkt: ImuBatchPacket) -> None:
        if not self._accepting_packets or self.state not in (
            CollectorState.RECORDING,
            CollectorState.STOPPING,
        ):
            return
        if self._auditor is not None:
            self._auditor.observe_packet(pkt)
        if self._write_queue is not None:
            self._write_queue.put_nowait((raw_bytes, pkt))

        # Downsample display points (~25 Hz) so WebSocket UI never lags 200 Hz capture.
        t_rel_ms = int((time.monotonic() - self._record_start_mono) * 1000)
        for row in pkt.samples:
            if (self._chart_sample_counter % CHART_DECIMATE_STRIDE) == 0:
                self._chart_pending.append(
                    [t_rel_ms, row[0], row[1], row[2], row[3], row[4], row[5]]
                )
            self._chart_sample_counter += 1

    def _on_ble_disconnect_callback(self) -> None:
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._schedule_unexpected_disconnect)

    def _schedule_unexpected_disconnect(self) -> None:
        if self.state in (CollectorState.COUNTDOWN, CollectorState.RECORDING):
            asyncio.create_task(self._handle_unexpected_disconnect())

    async def _handle_unexpected_disconnect(self) -> None:
        async with self._op_lock:
            if self.state == CollectorState.COUNTDOWN:
                self._cancel_requested = True
                if self._countdown_task is not None:
                    self._countdown_task.cancel()
                self.state = CollectorState.IDLE
                self._countdown_remaining_s = 0.0
                self.last_error = "BLE disconnected during countdown"
                self.last_gatt = None
                return

            if self.state == CollectorState.RECORDING:
                self._disconnected_mid_session = True
                await self._finalize_session_locked(
                    disconnected_unexpectedly=True,
                    stopped_early=False,
                    reason_override="BLE_DISCONNECTED_UNEXPECTEDLY",
                )
                self.last_gatt = None

    async def mark_event(self) -> Dict[str, Any]:
        async with self._op_lock:
            if self.state != CollectorState.RECORDING:
                raise RuntimeError("MARK is only valid during active recording")
            await self.ble_client.mark_event(self._active_session_id)
            self._marks_count += 1
            return self.get_snapshot()

    async def stop_session(self, reason_override: Optional[str] = None) -> Dict[str, Any]:
        async with self._op_lock:
            if self.state == CollectorState.COUNTDOWN:
                self._cancel_requested = True
                if self._countdown_task is not None:
                    self._countdown_task.cancel()
                self.state = CollectorState.IDLE
                self._countdown_remaining_s = 0.0
                return self.get_snapshot()

            if self.state != CollectorState.RECORDING:
                raise RuntimeError("No active recording to stop")

            if self._auto_stop_task is not None:
                self._auto_stop_task.cancel()
                self._auto_stop_task = None

            cfg = self._active_config
            elapsed = time.monotonic() - self._record_start_mono
            stopped_early = bool(
                cfg is not None and cfg.duration_s > 0.0 and elapsed < max(0.0, cfg.duration_s - 1.5)
            )
            await self._finalize_session_locked(
                disconnected_unexpectedly=False,
                stopped_early=stopped_early,
                reason_override=reason_override,
            )
            return self.get_snapshot()

    async def shutdown_cleanup(self) -> None:
        """Gracefully stop and flush active recordings on server shutdown / Ctrl+C."""
        if self.state == CollectorState.COUNTDOWN:
            self._cancel_requested = True
            if self._countdown_task is not None:
                self._countdown_task.cancel()
            self.state = CollectorState.IDLE
        elif self.state == CollectorState.RECORDING:
            try:
                await asyncio.wait_for(
                    self.stop_session(reason_override="INTERRUPTED_SIGINT"),
                    timeout=3.5,
                )
            except Exception:
                self._emergency_flush_sync(reason="INTERRUPTED_SIGINT")
        elif self._writer is not None:
            self._emergency_flush_sync(reason="INTERRUPTED_SIGINT")

        try:
            await asyncio.wait_for(self.ble_client.disconnect(), timeout=2.0)
        except Exception:
            pass

    def _emergency_flush_sync(self, reason: str) -> None:
        """Synchronous fail-safe flush + metadata finalize when async loop is aborting."""
        self._accepting_packets = False
        if self._write_queue is not None:
            self._write_queue.put(None)
        if self._writer_thread is not None:
            self._writer_thread.join(timeout=3.0)
            self._writer_thread = None
        self._write_queue = None

        if self._writer is not None:
            elapsed = (
                max(0.0, time.monotonic() - self._record_start_mono)
                if self._record_start_mono > 0
                else 0.0
            )
            report: Dict[str, Any] = {}
            if self._auditor is not None:
                report = self._auditor.build_report(
                    wall_elapsed_s=elapsed,
                    mtu_size=self.last_gatt.mtu_size if self.last_gatt else None,
                    direct_packets=self.ble_client.reassembler.direct_packets,
                    fragmented_packets=self.ble_client.reassembler.fragmented_packets,
                    reassembly_errors=self.ble_client.reassembler.reassembly_errors,
                    session_meta=self._active_meta,
                    stop_summary=None,
                )
            reasons = list(
                assess_session_quality(
                    report=report,
                    stop_summary=None,
                    disconnected_unexpectedly=False,
                    stopped_early=True,
                )[2]
            )
            if reason not in reasons:
                reasons.insert(0, reason)
            report["signal_quality"] = "ERROR"
            report["signal_ok"] = False
            report["quality_status"] = "ERROR"
            report["error_reasons"] = reasons
            cfg = self._active_config or SessionConfig()
            extra_meta = self._build_metadata_dict(
                cfg=cfg,
                meta=self._active_meta,
                elapsed_s=elapsed,
                stop_ack_status=None,
                signal_quality="ERROR",
                signal_ok=False,
                reasons=reasons,
                report=report,
            )
            self._writer.write_metadata(self._active_meta, None, extra_meta)
            self._writer.write_quality_report(report)
            self._writer.close()
            self._writer = None
            self._last_completed_session = extra_meta
        self.state = CollectorState.IDLE

    async def _finalize_session_locked(
        self,
        disconnected_unexpectedly: bool,
        stopped_early: bool,
        reason_override: Optional[str],
    ) -> None:
        self.state = CollectorState.STOPPING
        current_task = asyncio.current_task()
        if self._auto_stop_task is not None and self._auto_stop_task is not current_task:
            self._auto_stop_task.cancel()
        self._auto_stop_task = None

        stop_summary: Optional[StopSummaryPacket] = None
        stop_ack_status: Optional[int] = None
        if not disconnected_unexpectedly and self.ble_client.is_connected:
            try:
                ack, stop_summary = await self.ble_client.stop_session(
                    session_id=self._active_session_id,
                    timeout_s=8.0,
                )
                stop_ack_status = ack.status
            except Exception as exc:
                self.last_error = f"STOP_SESSION warning: {exc}"
                disconnected_unexpectedly = not self.ble_client.is_connected

        # Brief grace period to let trailing queued callbacks settle before stopping writer.
        await asyncio.sleep(0.05)
        self._accepting_packets = False
        await self._drain_writer_thread()

        elapsed = max(0.0, time.monotonic() - self._record_start_mono)
        report: Dict[str, Any] = {}
        if self._auditor is not None:
            report = self._auditor.build_report(
                wall_elapsed_s=elapsed,
                mtu_size=self.last_gatt.mtu_size if self.last_gatt else None,
                direct_packets=self.ble_client.reassembler.direct_packets,
                fragmented_packets=self.ble_client.reassembler.fragmented_packets,
                reassembly_errors=self.ble_client.reassembler.reassembly_errors,
                session_meta=self._active_meta,
                stop_summary=stop_summary,
            )

        signal_quality, signal_ok, reasons = assess_session_quality(
            report=report,
            stop_summary=stop_summary,
            disconnected_unexpectedly=disconnected_unexpectedly,
            stopped_early=stopped_early,
        )
        if reason_override and reason_override not in reasons:
            reasons.insert(0, reason_override)
            signal_quality = "ERROR"
            signal_ok = False
        if self._writer_error:
            reasons.append(f"WRITER_IO_ERROR:{self._writer_error}")
            signal_quality = "ERROR"
            signal_ok = False

        cfg = self._active_config or SessionConfig()
        extra_meta = self._build_metadata_dict(
            cfg=cfg,
            meta=self._active_meta,
            elapsed_s=elapsed,
            stop_ack_status=stop_ack_status,
            signal_quality=signal_quality,
            signal_ok=signal_ok,
            reasons=reasons,
            report=report,
        )

        report["signal_quality"] = signal_quality
        report["signal_ok"] = signal_ok
        report["quality_status"] = signal_quality
        report["usable_for"] = extra_meta["usable_for"]
        report["usable_for_training"] = extra_meta["usable_for_training"]
        report["error_reasons"] = reasons

        if self._writer is not None:
            self._writer.write_metadata(self._active_meta, stop_summary, extra_meta)
            self._writer.write_quality_report(report)
            self._writer.close()
            self._writer = None

        self._last_completed_session = extra_meta
        if reasons:
            self.last_error = f"Session {self._active_stem} marked ERROR: {', '.join(reasons)}"
        self._auditor = None
        self._active_meta = None
        self._active_config = None
        self.state = CollectorState.IDLE

    def update_session_metadata(
        self,
        stem: str,
        verified_label: Optional[str] = None,
        video_verified: Optional[bool] = None,
        step_count_gt: Optional[int] = None,
        clear_step_count_gt: bool = False,
        fall_event: Optional[bool] = None,
        fall_verified: Optional[bool] = None,
        notes: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Update verification and ground-truth labels on an existing session without altering RAW CSV."""
        meta_path = self.resolve_session_file(stem, "_meta.json")
        payload = json.loads(meta_path.read_text(encoding="utf-8"))

        if verified_label is not None:
            payload["verified_label"] = normalize_verified_label(verified_label)
        elif "verified_label" not in payload:
            payload["verified_label"] = "UNVERIFIED"

        if video_verified is not None:
            payload["video_verified"] = bool(video_verified)
        if clear_step_count_gt:
            payload["step_count_gt"] = None
        elif step_count_gt is not None:
            if int(step_count_gt) < 0:
                raise ValueError("step_count_gt must be >= 0")
            payload["step_count_gt"] = int(step_count_gt)
        if fall_event is not None:
            payload["fall_event"] = bool(fall_event)
        if fall_verified is not None:
            payload["fall_verified"] = bool(fall_verified)
        if notes is not None:
            payload["notes"] = notes

        signal_ok = bool(
            payload.get("signal_ok")
            if "signal_ok" in payload
            else (payload.get("quality_status") in ("PASS", "VALID"))
        )
        usable_for = compute_usable_for(
            signal_ok=signal_ok,
            verified_label=str(payload.get("verified_label", "UNVERIFIED")),
            video_verified=bool(payload.get("video_verified", False)),
            step_count_gt=payload.get("step_count_gt"),
            fall_verified=bool(payload.get("fall_verified", False)),
        )
        payload["usable_for"] = usable_for
        payload["usable_for_training"] = any(usable_for.values())

        meta_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        if (
            self._last_completed_session is not None
            and self._last_completed_session.get("stem") == payload.get("stem")
        ):
            self._last_completed_session = payload
        return payload

    def get_snapshot(self, pop_chart: bool = False) -> Dict[str, Any]:
        chart_points: List[List[int]] = []
        if pop_chart and self._chart_pending:
            while self._chart_pending:
                chart_points.append(self._chart_pending.popleft())

        elapsed_s = 0.0
        remaining_s: Optional[float] = None
        if self.state == CollectorState.RECORDING:
            elapsed_s = max(0.0, time.monotonic() - self._record_start_mono)
            if self._active_config and self._active_config.duration_s > 0.0:
                remaining_s = max(0.0, self._active_config.duration_s - elapsed_s)

        aud = self._auditor
        samples = aud.samples_received if aud else 0
        rate_hz = (samples / elapsed_s) if (elapsed_s > 0.25 and samples > 0) else 0.0

        return {
            "state": self.state.value,
            "ble": {
                "connected": self.ble_client.is_connected,
                "address": self.last_gatt.address if self.last_gatt else self.ble_client.target_address,
                "name": self.last_gatt.device_name if self.last_gatt else self.ble_client.device_name,
                "mtu": self.last_gatt.mtu_size if self.last_gatt else None,
                "status_text": self.last_status_text,
                "imu_config": self._last_imu_config,
            },
            "next_trial_id": self._next_trial_id,
            "countdown_remaining_s": round(self._countdown_remaining_s, 1),
            "active_session": {
                "stem": self._active_stem,
                "trial_id": self._active_trial_id,
                "session_id": self._active_session_id,
                "participant_id": self._active_config.participant_id if self._active_config else None,
                "session_type": self._active_config.session_type if self._active_config else None,
                "label_id": self._active_config.label_id if self._active_config else None,
                "label_name": _label_name(self._active_config.label_id) if self._active_config else None,
                "duration_target_s": self._active_config.duration_s if self._active_config else 0.0,
                "elapsed_s": round(elapsed_s, 2),
                "remaining_s": round(remaining_s, 2) if remaining_s is not None else None,
                "marks_count": self._marks_count,
            }
            if self.state != CollectorState.IDLE
            else None,
            "metrics": {
                "packets": aud.packets_received if aud else 0,
                "samples": samples,
                "missing": aud.missing_sample_count if aud else 0,
                "duplicates": aud.duplicate_sample_count if aud else 0,
                "out_of_order": aud.out_of_order_sample_count if aud else 0,
                "ts_invalid": aud.timestamp_invalid_samples if aud else 0,
                "acc_clipping": aud.acc_clipping_samples if aud else 0,
                "gyr_clipping": aud.gyr_clipping_samples if aud else 0,
                "rate_hz": round(rate_hz, 1),
            },
            "last_completed": self._last_completed_session,
            "last_error": self.last_error,
            "chart": chart_points,
        }

    def list_sessions(self) -> List[Dict[str, Any]]:
        sessions: List[Dict[str, Any]] = []
        for meta_path in self.data_dir.glob("**/*_meta.json"):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                stem = meta.get("stem") or meta_path.name.removesuffix("_meta.json")
                csv_path = meta_path.parent / f"{stem}.csv"
                meta["stem"] = stem
                meta["csv_exists"] = csv_path.exists()
                meta["csv_bytes"] = csv_path.stat().st_size if csv_path.exists() else 0
                sessions.append(meta)
            except Exception:
                continue

        sessions.sort(
            key=lambda s: (str(s.get("created_at_iso", "")), int(s.get("trial_id", 0) or 0)),
            reverse=True,
        )
        return sessions

    def resolve_session_file(self, stem: str, suffix: str) -> Path:
        if not _SAFE_STEM_RE.match(stem):
            raise ValueError("Invalid session stem")
        root = self.data_dir.resolve()
        for candidate in self.data_dir.glob(f"**/{stem}{suffix}"):
            resolved = candidate.resolve()
            if resolved.is_relative_to(root) and resolved.is_file():
                return resolved
        raise FileNotFoundError(f"Session file not found: {stem}{suffix}")
