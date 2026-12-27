from __future__ import annotations

import csv
import json
from pathlib import Path
import shutil

import cv2
from fastapi import FastAPI
from fastapi.testclient import TestClient
import numpy as np
import pytest

from tools.ground_truth.store import GroundTruthStore
from tools.ground_truth.video_pts import InMemoryFrameStreamer, read_video_metadata
from tools.ground_truth.video_step_counter import propose_step_eval_window
from tools.ground_truth.web_app import create_gt_router

REAL_DATASET_ROOT = Path("dataset")
HAS_REAL_DATASET = (REAL_DATASET_ROOT / "annotations" / "video_manifest.csv").exists()


def _create_isolated_gt_app(tmp_path: Path) -> tuple[FastAPI, Path]:
    """Use read-only real collected/videos while isolating writable annotations_dir inside tmp_path."""
    ann_dir = tmp_path / "annotations"
    ann_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REAL_DATASET_ROOT / "annotations" / "video_manifest.csv", ann_dir / "video_manifest.csv")
    src_cache = REAL_DATASET_ROOT / "annotations" / "sync_cache.json"
    if src_cache.exists():
        shutil.copy2(src_cache, ann_dir / "sync_cache.json")

    store = GroundTruthStore(dataset_root=REAL_DATASET_ROOT, annotations_dir=ann_dir)
    app = FastAPI()
    app.include_router(create_gt_router(store=store, frame_streamer=InMemoryFrameStreamer()))
    return app, ann_dir


@pytest.mark.skipif(not HAS_REAL_DATASET, reason="Real dataset not present")
def test_t065_vertical_rotation_and_vfr_pts():
    vp65 = REAL_DATASET_ROOT / "videos" / "P03" / "P03_heel_11kmh.MOV"
    vmeta = read_video_metadata(vp65)
    assert vmeta.rotation_deg == 90
    assert vmeta.width == 2160
    assert vmeta.height == 3840
    assert vmeta.vfr is True
    assert vmeta.frame_count > 5000
    assert float(vmeta.frame_pts_s[0]) == 0.0
    assert float(vmeta.frame_pts_s[-1]) <= vmeta.duration_s + 0.05
    assert np.all(np.diff(vmeta.frame_pts_s) > 0)

    # Verify T063 & T065 container PTS matches OpenCV CAP_PROP_POS_MSEC to < 2 ms (signed ctts fix)
    for vp in (REAL_DATASET_ROOT / "videos" / "P03" / "P03_heel_9kmh.MOV", vp65):
        vm = read_video_metadata(vp)
        cap = cv2.VideoCapture(str(vp))
        for fi in (0, 100, 1500, 3000):
            cap.set(cv2.CAP_PROP_POS_FRAMES, float(fi))
            ok, _ = cap.read()
            assert ok
            pos_s = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000.0
            assert abs(vm.pts_at(fi) - pos_s) < 0.002
        cap.release()


@pytest.mark.skipif(not HAS_REAL_DATASET, reason="Real dataset not present")
def test_five_pilot_trials_and_save_reload_roundtrip(tmp_path: Path):
    app, ann_dir = _create_isolated_gt_app(tmp_path)
    client = TestClient(app)

    # UI HTML loads cleanly with responsive zoom/ROI/IMU-zoom/Blind Review controls
    r_ui = client.get("/gt")
    assert r_ui.status_code == 200
    assert "M08.2/M08.3" in r_ui.text
    assert "ROI Bàn chân" in r_ui.text
    assert "Blind Review" in r_ui.text
    assert "5_REP_CLIPS" in r_ui.text
    assert "FULL_SEGMENT" in r_ui.text
    assert "DS Trial" in r_ui.text

    # 1. T053: USER_CONFIRMED 11.0 km/h + ACC clip @ 110.74s excluded from steady segment
    r_53 = client.get("/api/gt/trials/T053")
    assert r_53.status_code == 200
    d53 = r_53.json()
    assert d53["annotation"]["speed_kmh"] == 11.0
    assert d53["annotation"]["speed_source"] == "USER_CONFIRMED"
    seg53 = d53["annotation"]["segments"][0]
    assert seg53["verification_method"] == "PROTOCOL_LABEL"
    assert seg53["verified_label"] == "PENDING"
    assert seg53["imu_end_s"] < 110.0  # clip at 110.74s excluded
    assert len(d53["rep_clips_pct"]) == 5
    assert [c["pct"] for c in d53["rep_clips_pct"]] == [10, 30, 50, 70, 90]

    # 2. T054: GYR clip @ 111.46-111.48s excluded from steady segment
    d54 = client.get("/api/gt/trials/T054").json()
    assert d54["annotation"]["segments"][0]["imu_end_s"] < 110.5
    assert d54["imu_meta_summary"]["gyr_clip_total"] == 4

    # 3. T052 (hip-to-foot) & T063 (hand+foot)
    d52 = client.get("/api/gt/trials/T052").json()
    d63 = client.get("/api/gt/trials/T063").json()
    assert d52["annotation"]["intended_label"] == "HEEL"
    assert d63["annotation"]["intended_label"] == "HEEL"
    assert 0.0 <= d63["rep_clips_pct"][2]["t_video_s"] <= d63["video_meta"]["duration_s"]

    # 4. T065 vertical frame decoding returns upright portrait image (height > width) + Range 206 stream
    r_f65 = client.get("/api/gt/frame/T065?frame_idx=300&max_width=640")
    assert r_f65.status_code == 200
    assert r_f65.headers["X-Frame-Idx"] == "300"
    arr = np.frombuffer(r_f65.content, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    assert img is not None
    assert img.shape[0] > img.shape[1]  # upright portrait

    r_rng = client.get("/api/gt/video/T065", headers={"Range": "bytes=0-1023"})
    assert r_rng.status_code == 206
    assert r_rng.headers["Accept-Ranges"] == "bytes"
    assert len(r_rng.content) == 1024

    # 5. Step assist endpoint + standardized 60s window + OpenCV step detector on T063
    r_st = client.get("/api/gt/trials/T063/steps_assist?t_start_s=12&t_end_s=92")
    assert r_st.status_code == 200
    assert r_st.json()["estimated_steps_arm_cycle_2x"] > 100

    assert d63["step_eval_window"] is not None
    assert d63["step_eval_window"]["duration_s"] == 60.0
    assert d63["step_eval_window"]["clipped_by_duration"] is False

    short_win = propose_step_eval_window(12.0, 62.0, 0.0, 0.0, 70.0, 70.0, [], target_duration_s=60.0, sync_buffer_s=1.5)
    assert short_win.clipped_by_duration is True
    assert short_win.duration_s == pytest.approx(47.0, abs=0.05)

    r_vs = client.post("/api/gt/trials/T063/video_step_detect", json={"video_start_s": 24.95, "video_end_s": 29.95})
    assert r_vs.status_code == 200
    vs_data = r_vs.json()
    assert vs_data["step_count_video"] == 15
    assert len(vs_data["step_times_video_s"]) == 15

    # CV result must NOT auto-mark usable_step_counter = True or overwrite Foot Strike PENDING
    with (ann_dir / "ground_truth_annotations.csv").open("r", encoding="utf-8-sig", newline="") as f:
        mid_rows = {r["trial"]: r for r in csv.DictReader(f)}
    assert mid_rows["T063"]["step_count_method"] == "VIDEO_AUTO_ESTIMATED"
    assert mid_rows["T063"]["usable_step_counter"] == "False"
    assert mid_rows["T063"]["usable_foot_strike"] == "False"

    # 6. Multi-segment Save & Reload roundtrip + step GT scope + non-overwrite check
    # Verify initial unverified T052 does NOT auto-pass Step Counter from metadata alone
    assert mid_rows["T052"]["step_count_method"] == "META_UNVERIFIED"
    assert mid_rows["T052"]["usable_step_counter"] == "False"

    save_payload = {
        "offset_s": -0.35,
        "drift_s_per_s": 0.0,
        "sync_confidence": "SEGMENT_HIGH",
        "sync_method": "MANUAL_VERIFIED",
        "step_count_gt": 16,
        "step_gt_start_s": 24.6,
        "step_gt_end_s": 29.6,
        "step_count_scope": "STD_60S_VIDEO_STEP",
        "step_count_method": "VIDEO_VERIFIED",
        "step_eval_duration_s": 5.0,
        "step_verified_events_s": vs_data["step_times_video_s"] + [29.91],
        "manual_rotation_deg": 0,
        "trial_notes": "Test save T063",
        "segments": [
            {
                "anchor_domain": "video",
                "video_start_s": 12.0,
                "video_end_s": 90.0,
                "verified_label": "HEEL",
                "verification_method": "VIDEO_VERIFIED",
                "verification_scope": "FULL_SEGMENT",
                "notes": "Steady heel strike",
            },
            {
                "anchor_domain": "video",
                "video_start_s": 90.0,
                "video_end_s": 95.0,
                "verified_label": "TRANSITION",
                "verification_method": "PARTIAL_VIDEO_VERIFIED",
                "verification_scope": "5_REP_CLIPS",
                "notes": "Cooldown",
            },
        ],
    }
    r_sv = client.post("/api/gt/trials/T063/save", json=save_payload)
    assert r_sv.status_code == 200

    # Re-instantiate store from disk to verify persistence & non-overwrite guarantee
    store_reloaded = GroundTruthStore(dataset_root=REAL_DATASET_ROOT, annotations_dir=ann_dir)
    reloaded = store_reloaded.get_trial_detail("T063")["annotation"]
    assert len(reloaded["segments"]) == 2
    assert reloaded["segments"][0]["verified_label"] == "HEEL"
    assert reloaded["segments"][0]["verification_scope"] == "FULL_SEGMENT"
    assert reloaded["segments"][0]["imu_start_s"] == pytest.approx(11.65, abs=0.01)
    assert reloaded["segments"][0]["imu_end_s"] == pytest.approx(89.65, abs=0.01)
    assert reloaded["segments"][1]["verified_label"] == "TRANSITION"
    assert reloaded["segments"][1]["verification_scope"] == "5_REP_CLIPS"
    assert reloaded["step_gt_start_s"] == 24.6
    assert reloaded["step_gt_end_s"] == 29.6
    assert reloaded["step_count_scope"] == "STD_60S_VIDEO_STEP"
    assert reloaded["step_count_method"] == "VIDEO_VERIFIED"
    assert len(reloaded["step_verified_events_s"]) == 16

    # Check exported ground_truth_annotations.csv + expected class/holdout distribution
    csv_path = ann_dir / "ground_truth_annotations.csv"
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        csv_rows = list(csv.DictReader(f))
    t63_rows = [r for r in csv_rows if r["trial"] == "T063"]
    assert len(t63_rows) == 2
    assert t63_rows[0]["usable_foot_strike"] == "True"
    assert t63_rows[0]["usable_step_counter"] == "True"
    assert t63_rows[0]["verification_scope"] == "FULL_SEGMENT"
    assert t63_rows[1]["usable_foot_strike"] == "False"  # TRANSITION never usable for Foot Strike
    assert t63_rows[1]["verification_scope"] == "5_REP_CLIPS"
    t51_rows = [r for r in csv_rows if r["trial"] == "T051"]
    assert t51_rows[0]["dataset_split_role"] == "NATURAL_HOLDOUT_EVAL"
    assert t51_rows[0]["usable_foot_strike"] == "False"  # still PROTOCOL_LABEL / PENDING
    holdout = {r["trial"] for r in csv_rows if r["dataset_split_role"] == "NATURAL_HOLDOUT_EVAL"}
    assert holdout == {"T051", "T056", "T062"}
