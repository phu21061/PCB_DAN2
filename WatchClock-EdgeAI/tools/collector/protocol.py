"""Protocol v2 binary codecs and fragmentation reassembler matching ble_protocol.h."""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
import struct
from typing import List, Optional, Tuple

SERVICE_UUID = "12345678-1234-5678-1234-56789abcdef0"
BUTTON_UUID = "12345678-1234-5678-1234-56789abcdef1"
CTRL_UUID = "12345678-1234-5678-1234-56789abcdef2"
BMI260_UUID = "12345678-1234-5678-1234-56789abcdef3"
GPS_NMEA_UUID = "12345678-1234-5678-1234-56789abcdef4"
STATUS_UUID = "12345678-1234-5678-1234-56789abcdef5"
STREAM_UUID = "12345678-1234-5678-1234-56789abcdef6"

PROTO_VERSION = 2
IMU_BATCH_MAX_SAMPLES = 10
IMU_AXES_PER_SAMPLE = 6
IMU_BATCH_PKT_BYTES = 148
FRAG_HDR_BYTES = 2
GPS_SPEED_INVALID = 0xFFFF
CLIP_ABS_THRESHOLD_LSB = 32760

FLAG_TIMESTAMP_VALID = 1 << 0
FLAG_EVENT_MARK = 1 << 1
FLAG_FIFO_OVERFLOW = 1 << 2
FLAG_GYR_CLIPPING = 1 << 3
FLAG_ACC_CLIPPING = 1 << 4
FLAG_TAIL_LAST_PKT = 1 << 5

_BATCH_STRUCT = struct.Struct("<IQQHHBBBB60h")
_FRAG_HDR_STRUCT = struct.Struct("<BB")
_CTRL_CMD_STRUCT = struct.Struct("<BBHII")
_CTRL_ACK_STRUCT = struct.Struct("<BBhHBBII")
_SESSION_META_STRUCT = struct.Struct("<BBBBHHBBHHHIHHQ")
_STOP_SUMMARY_STRUCT = struct.Struct("<BBHIIIIIIIII")

assert _BATCH_STRUCT.size == IMU_BATCH_PKT_BYTES
assert _FRAG_HDR_STRUCT.size == FRAG_HDR_BYTES
assert _CTRL_CMD_STRUCT.size == 12
assert _CTRL_ACK_STRUCT.size == 16
assert _SESSION_META_STRUCT.size == 32
assert _STOP_SUMMARY_STRUCT.size == 40


class LabelId(IntEnum):
    UNLABELED_IDLE = 0
    WALK = 1
    HEEL_STRIKE = 2
    FOREFOOT_STRIKE = 3
    MIDFOOT_STRIKE = 4
    SYNC_GESTURE = 5
    TRANSITION = 6


class CtrlOpcode(IntEnum):
    START_SESSION = 0x01
    SET_LABEL = 0x02
    MARK_EVENT = 0x03
    STOP_SESSION = 0x04
    ACK_GROUP = 0x05
    NACK_RANGE = 0x06
    RESUME_SYNC = 0x07
    GET_INFO = 0x08
    SET_TIME_HMS = 0x09


class CtrlRspType(IntEnum):
    CMD_ACK = 0x81
    SESSION_META = 0x82
    STOP_SUMMARY = 0x83


@dataclass(frozen=True)
class ImuBatchPacket:
    seq_num: int
    first_sample_index: int
    t0_us: int
    session_id: int
    gps_speed_cms: int
    label_id: int
    sample_count: int
    flags: int
    dropped_batches: int
    samples: Tuple[Tuple[int, int, int, int, int, int], ...]

    @property
    def proto_ver(self) -> int:
        return (self.flags >> 6) & 0x03

    @property
    def timestamp_valid(self) -> bool:
        return (self.flags & FLAG_TIMESTAMP_VALID) != 0

    @property
    def is_tail_last(self) -> bool:
        return (self.flags & FLAG_TAIL_LAST_PKT) != 0

    @property
    def fifo_overflow(self) -> bool:
        return (self.flags & FLAG_FIFO_OVERFLOW) != 0

    @property
    def acc_clipping_flag(self) -> bool:
        return (self.flags & FLAG_ACC_CLIPPING) != 0

    @property
    def gyr_clipping_flag(self) -> bool:
        return (self.flags & FLAG_GYR_CLIPPING) != 0


@dataclass(frozen=True)
class CtrlAckPacket:
    rsp_type: int
    cmd_opcode: int
    status: int
    session_id: int
    label_id: int
    reserved: int
    applied_seq: int
    applied_t_ms: int


@dataclass(frozen=True)
class SessionMetaPacket:
    rsp_type: int
    proto_ver: int
    chip_id: int
    axis_convention: int
    session_id: int
    odr_hz: int
    accel_range_g: int
    phy_mode: int
    gyro_range_dps: int
    accel_lsb_per_g: int
    clip_abs_threshold_lsb: int
    gyro_lsb_per_1000dps: int
    ring_capacity_batches: int
    effective_mtu: int
    start_sample_index: int


@dataclass(frozen=True)
class StopSummaryPacket:
    rsp_type: int
    proto_ver: int
    session_id: int
    total_batches_generated: int
    total_samples_generated: int
    total_dropped_batches: int
    fifo_overflow_count: int
    i2c_error_count: int
    acc_clipping_samples: int
    gyr_clipping_samples: int
    untimestamped_samples: int
    duration_ms: int


def encode_ctrl_cmd(
    opcode: CtrlOpcode,
    arg_u8: int = 0,
    session_id: int = 0,
    arg_u32_a: int = 0,
    arg_u32_b: int = 0,
) -> bytes:
    return _CTRL_CMD_STRUCT.pack(
        int(opcode),
        arg_u8 & 0xFF,
        session_id & 0xFFFF,
        arg_u32_a & 0xFFFFFFFF,
        arg_u32_b & 0xFFFFFFFF,
    )


def decode_batch_packet(data: bytes) -> ImuBatchPacket:
    if len(data) != IMU_BATCH_PKT_BYTES:
        raise ValueError(f"Expected {IMU_BATCH_PKT_BYTES} bytes, got {len(data)}")
    fields = _BATCH_STRUCT.unpack(data)
    (
        seq_num,
        first_sample_index,
        t0_us,
        session_id,
        gps_speed_cms,
        label_id,
        sample_count,
        flags,
        dropped_batches,
    ) = fields[:9]
    if sample_count == 0 or sample_count > IMU_BATCH_MAX_SAMPLES:
        raise ValueError(f"Invalid sample_count={sample_count}")
    flat = fields[9:]
    rows: List[Tuple[int, int, int, int, int, int]] = []
    for idx in range(sample_count):
        base = idx * IMU_AXES_PER_SAMPLE
        rows.append(
            (
                flat[base],
                flat[base + 1],
                flat[base + 2],
                flat[base + 3],
                flat[base + 4],
                flat[base + 5],
            )
        )
    return ImuBatchPacket(
        seq_num=seq_num,
        first_sample_index=first_sample_index,
        t0_us=t0_us,
        session_id=session_id,
        gps_speed_cms=gps_speed_cms,
        label_id=label_id,
        sample_count=sample_count,
        flags=flags,
        dropped_batches=dropped_batches,
        samples=tuple(rows),
    )


def decode_ctrl_response(data: bytes):
    if not data:
        raise ValueError("Empty CTRL notification")
    rsp_type = data[0]
    if rsp_type == CtrlRspType.CMD_ACK and len(data) == _CTRL_ACK_STRUCT.size:
        return CtrlAckPacket(*_CTRL_ACK_STRUCT.unpack(data))
    if rsp_type == CtrlRspType.SESSION_META and len(data) == _SESSION_META_STRUCT.size:
        return SessionMetaPacket(*_SESSION_META_STRUCT.unpack(data))
    if rsp_type == CtrlRspType.STOP_SUMMARY and len(data) == _STOP_SUMMARY_STRUCT.size:
        return StopSummaryPacket(*_STOP_SUMMARY_STRUCT.unpack(data))
    raise ValueError(f"Unknown CTRL response type=0x{rsp_type:02x} len={len(data)}")


class StreamReassembler:
    """Handles both full 148 B notifications and 2 B ble_frag_hdr fragments."""

    def __init__(self) -> None:
        self._seq_low: Optional[int] = None
        self._frag_total: int = 0
        self._next_idx: int = 0
        self._buf = bytearray()
        self.reassembly_errors: int = 0
        self.fragmented_packets: int = 0
        self.direct_packets: int = 0

    def reset(self) -> None:
        self._seq_low = None
        self._frag_total = 0
        self._next_idx = 0
        self._buf.clear()

    def feed(self, payload: bytes) -> Optional[bytes]:
        if len(payload) == IMU_BATCH_PKT_BYTES:
            if self._seq_low is not None:
                self.reassembly_errors += 1
                self.reset()
            self.direct_packets += 1
            return payload

        if len(payload) <= FRAG_HDR_BYTES:
            self.reassembly_errors += 1
            return None

        seq_low, frag_info = _FRAG_HDR_STRUCT.unpack(payload[:FRAG_HDR_BYTES])
        frag_idx = (frag_info >> 4) & 0x0F
        frag_total = frag_info & 0x0F
        chunk = payload[FRAG_HDR_BYTES:]

        if frag_total == 0 or frag_idx >= frag_total:
            self.reassembly_errors += 1
            self.reset()
            return None

        if frag_idx == 0:
            if self._seq_low is not None:
                self.reassembly_errors += 1
            self._seq_low = seq_low
            self._frag_total = frag_total
            self._next_idx = 1
            self._buf = bytearray(chunk)
        else:
            if (
                self._seq_low != seq_low
                or self._frag_total != frag_total
                or self._next_idx != frag_idx
            ):
                self.reassembly_errors += 1
                self.reset()
                return None
            self._buf.extend(chunk)
            self._next_idx += 1

        if self._next_idx == self._frag_total:
            raw = bytes(self._buf)
            self.reset()
            if len(raw) != IMU_BATCH_PKT_BYTES:
                self.reassembly_errors += 1
                return None
            self.fragmented_packets += 1
            return raw

        return None
