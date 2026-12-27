from __future__ import annotations

import asyncio
import csv
import json
from pathlib import Path
import struct
import time

from fastapi.testclient import TestClient

from tools.collector.ble_client import GattDiscoveryResult
from tools.collector.protocol import (
    FLAG_TIMESTAMP_VALID,
    IMU_BATCH_PKT_BYTES,
    CtrlAckPacket,
    CtrlRspType,
    ImuBatchPacket,
    LabelId,
    SessionMetaPacket,
    StopSummaryPacket,
    decode_batch_packet,
)
from tools.collector.session_manager import CollectorSessionManager, CollectorState
from tools.collector.web_server import create_app, is_loopback_host, is_trusted_client_host


def _pack_batch(
    seq_num: int,
    first_idx: int,
    t0_us: int,
    session_id: int,
    label_id: int,
    rows: list[tuple[int, int, int, int, int, int]],
    flags: int = (2 << 6) | FLAG_TIMESTAMP_VALID,
) -> tuple[bytes, ImuBatchPacket]:
    flat = []
    for r in rows:
        flat.extend(r)
    while len(flat) < 60:
        flat.append(0)
    raw = struct.pack(
        "<IQQHHBBBB60h",
        seq_num,
        first_idx,
        t0_us,
        session_id,
        0xFFFF,
        label_id,
        len(rows),
        flags,
        0,
        *flat,
    )
    assert len(raw) == IMU_BATCH_PKT_BYTES
    return raw, decode_batch_packet(raw)


class FakeReassembler:
    direct_packets = 0
    fragmented_packets = 0
    reassembly_errors = 0


class FakeBleClient:
    def __init__(self) -> None:
        self.device_name = "watch_clock_bringup"
        self.target_address = "02:00:00:00:00:01"
        self._connected = False
        self._on_batch = None
        self._on_disconnect = None
        self.reassembler = FakeReassembler()
        self.sent_batches = 0
        self.sent_samples = 0
        self.marks = 0

    @property
    def is_connected(self) -> bool:
        return self._connected

    async def scan_and_connect(self, timeout_s: float = 12.0, on_disconnect=None) -> GattDiscoveryResult:
        self._connected = True
        self._on_disconnect = on_disconnect
        return GattDiscoveryResult(
            device_name=self.device_name,
            address=self.target_address or "02:00:00:00:00:01",
            mtu_size=247,
            char_uuids=[],
            has_stream=True,
            has_ctrl=True,
            has_status=True,
            stream_has_ccc=True,
            ctrl_has_ccc=True,
        )

    async def read_status_text(self) -> str:
        return "TIME=12:00:00;OLED=ok(0x3c);BMI260=ready,id=27,samples=100"

    async def subscribe_stream_and_ctrl(self, on_batch) -> None:
        self._on_batch = on_batch

    def set_batch_callback(self, on_batch) -> None:
        self._on_batch = on_batch

    async def start_session(self, session_id: int, label_id: int, timeout_s: float = 5.0):
        self.sent_batches = 0
        self.sent_samples = 0
        ack = CtrlAckPacket(CtrlRspType.CMD_ACK, 0x01, 0, session_id, label_id, 0, 0, 100)
        meta = SessionMetaPacket(
            CtrlRspType.SESSION_META, 2, 0x27, 0, session_id, 200, 8, 1, 1000, 4096, 32760, 32768, 64, 247, 1000
        )
        return ack, meta

    async def mark_event(self, session_id: int):
        self.marks += 1
        return CtrlAckPacket(CtrlRspType.CMD_ACK, 0x03, 0, session_id, 2, 0, self.sent_batches, 200)

    async def stop_session(self, session_id: int, timeout_s: float = 8.0):
        ack = CtrlAckPacket(CtrlRspType.CMD_ACK, 0x04, 0, session_id, 2, 0, self.sent_batches, 500)
        summary = StopSummaryPacket(
            CtrlRspType.STOP_SUMMARY,
            2,
            session_id,
            self.sent_batches,
            self.sent_samples,
            0,
            0,
            0,
            0,
            0,
            0,
            400,
        )
        return ack, summary

    async def disconnect(self) -> None:
        self._connected = False

    def push_batch(self, raw: bytes, pkt: ImuBatchPacket) -> None:
        self.sent_batches += 1
        self.sent_samples += pkt.sample_count
        self.reassembler.direct_packets += 1
        if self._on_batch is not None:
            self._on_batch(raw, pkt)

    def trigger_abrupt_disconnect(self) -> None:
        self._connected = False
        if self._on_disconnect is not None:
            self._on_disconnect()


def test_trusted_network_checks() -> None:
    assert is_trusted_client_host("127.0.0.1")
    assert is_trusted_client_host("192.168.1.42")
    assert is_trusted_client_host("10.0.0.12")
    assert is_trusted_client_host("::ffff:192.168.1.50")
    assert not is_trusted_client_host("8.8.8.8")
    assert is_loopback_host("127.0.0.1")
    assert not is_loopback_host("192.168.1.42")


def test_pin_auth_required_and_ws_guard(tmp_path: Path) -> None:
    mgr = CollectorSessionManager(tmp_path, client_factory=FakeBleClient)
    app = create_app(mgr, pin="654321", require_local_auth=True)
    with TestClient(app) as client:
        assert client.get("/api/state").status_code == 401
        assert client.post("/api/auth/login", json={"pin": "000000"}).status_code == 401
        login = client.post("/api/auth/login", json={"pin": "654321"})
        assert login.status_code == 200
        tok = login.json()["token"]
        assert client.get("/api/state", headers={"X-Collector-Token": tok}).status_code == 200

        with client.websocket_connect(f"/ws?token={tok}") as ws:
            snap = ws.receive_json()
            assert snap["state"] == "IDLE"


def test_recording_auto_stop_csv_download_and_single_session_lock(tmp_path: Path) -> None:
    fake = FakeBleClient()
    mgr = CollectorSessionManager(tmp_path, client_factory=lambda: fake)
    app = create_app(mgr, pin="123456", require_local_auth=False)

    with TestClient(app) as client:
        res = client.post("/api/ble/connect", json={"address": "02:00:00:00:00:01"})
        assert res.status_code == 200
        assert res.json()["ble"]["connected"] is True

        # Start countdown (5s) -> cannot start second session -> cancel countdown leaves 0 sessions
        s0 = client.post(
            "/api/session/start",
            json={"participant_id": "P01", "label_id": int(LabelId.HEEL_STRIKE), "duration_s": 5.0, "countdown_s": 5},
        )
        assert s0.status_code == 200
        assert s0.json()["state"] == "COUNTDOWN"
        dup = client.post(
            "/api/session/start",
            json={"participant_id": "P01", "label_id": int(LabelId.HEEL_STRIKE), "duration_s": 5.0, "countdown_s": 5},
        )
        assert dup.status_code == 409
        assert client.post("/api/session/stop").json()["state"] == "IDLE"
        assert client.get("/api/sessions").json()["sessions"] == []

        # Start real recording with countdown=0 and auto-stop in 0.45s
        s1 = client.post(
            "/api/session/start",
            json={
                "participant_id": "P01",
                "session_type": "PILOT",
                "label_id": int(LabelId.FOREFOOT_STRIKE),
                "speed_kmh": 10.5,
                "environment": "Track",
                "duration_s": 0.45,
                "countdown_s": 0,
            },
        )
        assert s1.status_code == 200
        assert s1.json()["state"] == "RECORDING"
        sid = s1.json()["active_session"]["session_id"]

        # Push 2 batches (20 raw samples at +/-8g: ~4096 LSB = 1g, +/-1000 dps: 32.768 LSB/dps)
        rows0 = [(-120 + i, 500 - i, 4096, -200 + i, 300, -50) for i in range(10)]
        rows1 = [(-220 + i, 400 - i, 4096, -100 + i, 250, -30) for i in range(10)]
        fake.push_batch(*_pack_batch(0, 1000, 1_000_000, sid, int(LabelId.FOREFOOT_STRIKE), rows0))
        fake.push_batch(*_pack_batch(1, 1010, 1_050_000, sid, int(LabelId.FOREFOOT_STRIKE), rows1))
        assert client.post("/api/session/mark").status_code == 200

        # Wait for auto-stop
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            st = client.get("/api/state").json()
            if st["state"] == "IDLE":
                break
            time.sleep(0.05)

        sessions = client.get("/api/sessions").json()["sessions"]
        assert len(sessions) == 1
        meta = sessions[0]
        assert meta["signal_quality"] == "PASS"
        assert meta["signal_ok"] is True
        assert meta["imu_acc_range_g"] == 8
        assert meta["imu_gyr_range_dps"] == 1000
        assert meta["odr_hz"] == 200
        assert meta["intended_label"] == "FOREFOOT_STRIKE"
        assert meta["verified_label"] == "UNVERIFIED"
        assert meta["video_verified"] is False
        # Unverified sessions must NOT be usable for training any task yet
        assert meta["usable_for"] == {
            "foot_strike": False,
            "step_counter": False,
            "fall_detection": False,
        }
        assert meta["usable_for_training"] is False
        assert meta["samples_received"] == 20
        assert meta["marks_count"] == 1
        assert meta["speed_kmh"] == 10.5
        assert meta["environment"] == "Track"

        # Verify dynamic Python +/-8g scaling and per-axis quantiles via /audit endpoint
        audit = client.get(f"/api/sessions/{meta['stem']}/audit").json()
        assert audit["imu_config"]["accel_lsb_per_g"] == 4096
        assert audit["axes"]["az"]["mean_phys"] == 1.0
        assert audit["range_assessment"]["acc_utilization_pct"] > 10.0
        assert "abs_p99" in audit["axes"]["ax"] and "abs_p99_9" in audit["axes"]["ax"]

        # Update only step_count_gt -> only step_counter unlocks cleanly
        p1 = client.patch(
            f"/api/sessions/{meta['stem']}/metadata",
            json={"step_count_gt": 112},
        )
        assert p1.status_code == 200
        assert p1.json()["session"]["usable_for"] == {
            "foot_strike": False,
            "step_counter": True,
            "fall_detection": False,
        }

        # Verify video + label -> all 3 tasks cleanly reflect verified GT
        p2 = client.patch(
            f"/api/sessions/{meta['stem']}/metadata",
            json={"verified_label": "FOREFOOT_STRIKE", "video_verified": True},
        )
        assert p2.status_code == 200
        assert p2.json()["session"]["usable_for"] == {
            "foot_strike": True,
            "step_counter": True,
            "fall_detection": True,
        }

        csv_res = client.get(f"/api/sessions/{meta['stem']}/csv")
        assert csv_res.status_code == 200
        parsed = list(csv.DictReader(csv_res.text.splitlines()))
        assert len(parsed) == 20
        assert parsed[0]["sample_index"] == "1000"
        assert parsed[0]["ax"] == "-120"
        assert parsed[0]["az"] == "4096"
        assert parsed[19]["sample_index"] == "1019"

        # Next trial auto-increments without overwriting
        st_after = client.get("/api/state").json()
        assert st_after["next_trial_id"] == meta["trial_id"] + 1


def test_unexpected_disconnect_preserves_data_and_marks_error(tmp_path: Path) -> None:
    fake = FakeBleClient()
    mgr = CollectorSessionManager(tmp_path, client_factory=lambda: fake)
    app = create_app(mgr, pin="123456", require_local_auth=False)

    with TestClient(app) as client:
        assert client.post("/api/ble/connect", json={}).status_code == 200
        s = client.post(
            "/api/session/start",
            json={"participant_id": "P02", "label_id": int(LabelId.HEEL_STRIKE), "duration_s": 30.0, "countdown_s": 0},
        ).json()
        sid = s["active_session"]["session_id"]

        rows0 = [(10, 20, 16380, 1, 2, 3) for _ in range(10)]
        fake.push_batch(*_pack_batch(0, 500, 2_000_000, sid, int(LabelId.HEEL_STRIKE), rows0))
        fake.trigger_abrupt_disconnect()

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if client.get("/api/state").json()["state"] == "IDLE":
                break
            time.sleep(0.05)

        sessions = client.get("/api/sessions").json()["sessions"]
        assert len(sessions) == 1
        meta = sessions[0]
        assert meta["signal_quality"] == "ERROR"
        assert meta["signal_ok"] is False
        assert meta["usable_for_training"] is False
        assert "BLE_DISCONNECTED_UNEXPECTEDLY" in meta["error_reasons"]
        assert meta["samples_received"] == 10

        csv_res = client.get(f"/api/sessions/{meta['stem']}/csv")
        assert csv_res.status_code == 200
        assert len(list(csv.DictReader(csv_res.text.splitlines()))) == 10


def test_missing_sample_clipping_and_non_overwrite_marked_error(tmp_path: Path) -> None:
    fake = FakeBleClient()
    mgr = CollectorSessionManager(tmp_path, client_factory=lambda: fake)
    app = create_app(mgr, pin="123456", require_local_auth=False)

    with TestClient(app) as client:
        assert client.post("/api/ble/connect", json={}).status_code == 200
        s1 = client.post(
            "/api/session/start",
            json={"participant_id": "P03", "label_id": int(LabelId.HEEL_STRIKE), "duration_s": 0.4, "countdown_s": 0},
        ).json()
        sid1 = s1["active_session"]["session_id"]
        rows_clip = [(32765 if i == 0 else i, 0, 16384, 0, 0, 0) for i in range(10)]
        rows_gap = [(i, 0, 16384, 0, 0, 0) for i in range(10)]
        fake.push_batch(*_pack_batch(0, 100, 1_000_000, sid1, int(LabelId.HEEL_STRIKE), rows_clip))
        fake.push_batch(*_pack_batch(1, 120, 1_100_000, sid1, int(LabelId.HEEL_STRIKE), rows_gap))  # 10 samples missing!

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if client.get("/api/state").json()["state"] == "IDLE":
                break
            time.sleep(0.05)

        # Second trial for same P03/HEEL_STRIKE with step_count_gt passes signal & step_counter without overwriting T001
        s2 = client.post(
            "/api/session/start",
            json={
                "participant_id": "P03",
                "session_type": "PILOT",
                "label_id": int(LabelId.WALK),
                "step_count_gt": 85,
                "duration_s": 0.35,
                "countdown_s": 0,
            },
        ).json()
        sid2 = s2["active_session"]["session_id"]
        fake.push_batch(*_pack_batch(0, 200, 2_000_000, sid2, int(LabelId.WALK), rows_gap))

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if client.get("/api/state").json()["state"] == "IDLE":
                break
            time.sleep(0.05)

        sessions = client.get("/api/sessions").json()["sessions"]
        assert len(sessions) == 2
        by_tid = {s["trial_id"]: s for s in sessions}
        assert by_tid[1]["signal_quality"] == "ERROR"
        assert by_tid[1]["usable_for"]["step_counter"] is False
        assert by_tid[1]["missing_sample_count"] == 10
        assert by_tid[1]["acc_clipping_samples"] == 1
        assert by_tid[2]["signal_quality"] == "PASS"
        assert by_tid[2]["usable_for"] == {
            "foot_strike": False,
            "step_counter": True,
            "fall_detection": False,
        }
        assert by_tid[1]["stem"] != by_tid[2]["stem"]


def test_ws_close_keeps_recording_and_shutdown_preserves_files(tmp_path: Path) -> None:
    fake = FakeBleClient()
    mgr = CollectorSessionManager(tmp_path, client_factory=lambda: fake)
    app = create_app(mgr, pin="123456", require_local_auth=False)

    with TestClient(app) as client:
        assert client.post("/api/ble/connect", json={}).status_code == 200
        with client.websocket_connect("/ws") as ws:
            _ = ws.receive_json()
            s = client.post(
                "/api/session/start",
                json={"participant_id": "P04", "session_type": "TEST", "duration_s": 60.0, "countdown_s": 0},
            ).json()
            sid = s["active_session"]["session_id"]
            rows0 = [(10, 20, 4096, 1, 2, 3) for _ in range(10)]
            fake.push_batch(*_pack_batch(0, 10, 1_000_000, sid, int(LabelId.WALK), rows0))

        # Browser WebSocket closed cleanly; recording MUST remain active and accept trailing batches
        assert client.get("/api/state").json()["state"] == "RECORDING"
        rows1 = [(11, 21, 4096, 2, 3, 4) for _ in range(10)]
        fake.push_batch(*_pack_batch(1, 20, 1_050_000, sid, int(LabelId.WALK), rows1))

    # Exiting TestClient triggers FastAPI lifespan shutdown (Ctrl+C simulation)
    sessions = mgr.list_sessions()
    assert len(sessions) == 1
    saved = sessions[0]
    assert saved["signal_quality"] == "ERROR"
    assert "INTERRUPTED_SIGINT" in saved["error_reasons"]
    assert saved["samples_received"] == 20
    assert saved["csv_exists"] is True
    assert saved["csv_bytes"] > 0
