"""Unit tests for M07.5 Android export conversion and dataset synchronization."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
import struct
import zipfile

from fastapi.testclient import TestClient

from tools.collector.android_sync import bin_to_csv, import_session_bundle_bytes
from tools.collector.protocol import FLAG_TAIL_LAST_PKT, FLAG_TIMESTAMP_VALID, IMU_BATCH_PKT_BYTES
from tools.collector.session_manager import CollectorSessionManager
from tools.collector.stream_writer import CSV_HEADER
from tools.collector.web_server import create_app

_BATCH_STRUCT = struct.Struct("<IQQHHBBBB60h")


def _make_148b_batch(seq_num: int, first_idx: int, t0_us: int, sid: int, ts_valid: bool = True) -> bytes:
    flags = (2 << 6) | (FLAG_TIMESTAMP_VALID if ts_valid else 0) | FLAG_TAIL_LAST_PKT
    samples = []
    for i in range(10):
        samples.extend([-32768 if i == 0 else i * 10, i - 5, 4096, i * 3, -i * 4, 32767 if i == 9 else i])
    return _BATCH_STRUCT.pack(seq_num, first_idx, t0_us, sid, 0xFFFF, 2, 10, flags, 0, *samples)


def _make_bundle_zip(stem: str, session_uuid: str, verified_label: str | None = None, video_verified: bool = False) -> bytes:
    meta = {
        "schema_version": 2,
        "session_uuid": session_uuid,
        "stem": stem,
        "participant_id": "P03",
        "trial_id": 4,
        "session_type": "PILOT",
        "session_id": 210,
        "odr_hz": 200,
        "imu_acc_range_g": 8,
        "imu_gyr_range_dps": 1000,
        "verified_label": verified_label,
        "video_verified": video_verified,
        "step_count_gt": 20 if video_verified else None,
        "fall_event": False if video_verified else None,
        "fall_verified": False,
        "notes": "GT updated" if video_verified else "",
        "signal_quality": "PASS",
        "signal_ok": True,
        "usable_for": {
            "foot_strike": bool(video_verified and verified_label),
            "step_counter": bool(video_verified),
            "fall_detection": bool(video_verified),
        },
        "bin_file": f"{stem}.bin",
    }
    report = {
        "session_uuid": session_uuid,
        "stem": stem,
        "signal_quality": "PASS",
        "signal_ok": True,
        "usable_for": meta["usable_for"],
    }
    raw_bin = _make_148b_batch(0, 0, 1000000, 210, ts_valid=True) + _make_148b_batch(1, 10, 0, 210, ts_valid=False)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{stem}/{stem}.bin", raw_bin)
        zf.writestr(f"{stem}/{stem}_meta.json", json.dumps(meta))
        zf.writestr(f"{stem}/{stem}_quality_report.json", json.dumps(report))
    return buf.getvalue()


def test_bin_to_csv_schema_and_raw_preservation(tmp_path: Path) -> None:
    bin_path = tmp_path / "sample.bin"
    csv_path = tmp_path / "sample.csv"
    bin_path.write_bytes(_make_148b_batch(0, 50, 2_000_000, 99, ts_valid=True))
    assert bin_to_csv(bin_path, csv_path, odr_hz=200) == 10

    with csv_path.open("r", encoding="utf-8") as fp:
        rows = list(csv.reader(fp))
    assert rows[0] == CSV_HEADER
    assert len(rows) == 11
    assert rows[1][0] == "50"
    assert rows[1][1] == "2000000"
    assert rows[1][2] == "1"
    assert rows[1][3] == "-32768"
    assert rows[2][1] == "2005000"
    assert rows[10][8] == "32767"


def test_import_bundle_preserves_raw_and_updates_ground_truth_by_uuid(tmp_path: Path) -> None:
    z1 = _make_bundle_zip("T004_run_aaaa", "11111111-2222-3333-4444-555555555555", verified_label=None, video_verified=False)
    res1 = import_session_bundle_bytes(tmp_path, z1)
    assert res1["status"] == "imported"
    assert res1["csv_rows"] == 20
    target_dir = Path(res1["target_dir"])
    bin_before = (target_dir / "T004_run_aaaa.bin").read_bytes()
    csv_before = (target_dir / "T004_run_aaaa.csv").read_bytes()
    assert len(bin_before) == 2 * IMU_BATCH_PKT_BYTES

    # Same UUID without GT change -> skipped_duplicate
    res_dup = import_session_bundle_bytes(tmp_path, z1)
    assert res_dup["status"] == "skipped_duplicate"

    # Same UUID with updated Ground Truth -> updates metadata ONLY, never touches .bin or .csv
    z2 = _make_bundle_zip("T004_run_aaaa", "11111111-2222-3333-4444-555555555555", verified_label="HEEL_STRIKE", video_verified=True)
    res_upd = import_session_bundle_bytes(tmp_path, z2)
    assert res_upd["status"] == "updated_ground_truth"
    assert (target_dir / "T004_run_aaaa.bin").read_bytes() == bin_before
    assert (target_dir / "T004_run_aaaa.csv").read_bytes() == csv_before
    meta_after = json.loads((target_dir / "T004_run_aaaa_meta.json").read_text(encoding="utf-8"))
    assert meta_after["verified_label"] == "HEEL_STRIKE"
    assert meta_after["usable_for"]["foot_strike"] is True


def test_web_api_import_bundle_and_zip_slip_rejection(tmp_path: Path) -> None:
    mgr = CollectorSessionManager(data_dir=tmp_path)
    app = create_app(manager=mgr, pin="123456", require_local_auth=True)
    client = TestClient(app)

    bundle = _make_bundle_zip("T005_run_bbbb", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    unauth = client.post("/api/sessions/import_bundle", content=bundle)
    assert unauth.status_code == 401

    tok = client.post("/api/auth/login", json={"pin": "123456"}).json()["token"]
    ok = client.post("/api/sessions/import_bundle", content=bundle, headers={"X-Collector-Token": tok})
    assert ok.status_code == 200
    assert ok.json()["status"] == "imported"
    assert len(client.get("/api/sessions", headers={"X-Collector-Token": tok}).json()["sessions"]) == 1

    # Zip Slip path traversal must be rejected with 422
    bad_buf = io.BytesIO()
    with zipfile.ZipFile(bad_buf, "w") as zf:
        zf.writestr("../../evil_meta.json", "{}")
    bad = client.post("/api/sessions/import_bundle", content=bad_buf.getvalue(), headers={"X-Collector-Token": tok})
    assert bad.status_code == 422
