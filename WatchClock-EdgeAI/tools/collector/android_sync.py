"""M07.5 export conversion and dataset synchronization from Android Collector to Python Collector."""

from __future__ import annotations

import csv
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any, Dict, List, Optional
import zipfile

from .protocol import IMU_BATCH_PKT_BYTES, decode_batch_packet
from .quality_auditor import analyze_csv_file
from .session_manager import compute_usable_for, normalize_verified_label
from .stream_writer import CSV_HEADER

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,96}$")
ANDROID_SESSIONS_DEVICE_DIR = "/sdcard/Android/data/com.watchclock.app/files/watch_clock_sessions"
MAX_BUNDLE_UNCOMPRESSED_BYTES = 128 * 1024 * 1024
_GT_FIELDS = (
    "verified_label",
    "video_verified",
    "step_count_gt",
    "fall_event",
    "fall_verified",
    "notes",
)


def _safe_token(raw: Any, fallback: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(raw or "").strip()).strip("_.")
    if not text or not _SAFE_TOKEN_RE.match(text):
        return fallback
    return text[:96]


def bin_to_csv(bin_path: Path, csv_path: Path, odr_hz: int = 200) -> int:
    """Convert raw 148-byte protocol v2 .bin packets into Python Collector 15-column CSV."""
    odr = int(odr_hz) if odr_hz and int(odr_hz) > 0 else 200
    sample_period_us = round(1_000_000 / odr)
    raw = bin_path.read_bytes()
    whole_pkts = len(raw) // IMU_BATCH_PKT_BYTES

    csv_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = csv_path.with_suffix(".csv.tmp")
    row_count = 0
    try:
        with tmp_path.open("w", newline="", encoding="utf-8") as fp:
            writer = csv.writer(fp)
            writer.writerow(CSV_HEADER)
            for idx_pkt in range(whole_pkts):
                chunk = raw[idx_pkt * IMU_BATCH_PKT_BYTES : (idx_pkt + 1) * IMU_BATCH_PKT_BYTES]
                pkt = decode_batch_packet(chunk)
                ts_valid_int = 1 if pkt.timestamp_valid else 0
                for off, (ax, ay, az, gx, gy, gz) in enumerate(pkt.samples):
                    sample_index = pkt.first_sample_index + off
                    ts_us = pkt.t0_us + off * sample_period_us if pkt.timestamp_valid else 0
                    writer.writerow(
                        [
                            sample_index,
                            ts_us,
                            ts_valid_int,
                            ax,
                            ay,
                            az,
                            gx,
                            gy,
                            gz,
                            pkt.session_id,
                            pkt.seq_num,
                            pkt.label_id,
                            pkt.flags,
                            pkt.gps_speed_cms,
                            pkt.dropped_batches,
                        ]
                    )
                    row_count += 1
        tmp_path.replace(csv_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    return row_count


def _find_existing_meta_by_uuid(dataset_root: Path, session_uuid: str) -> Optional[Path]:
    if not dataset_root.exists() or not session_uuid:
        return None
    for meta_file in dataset_root.rglob("*_meta.json"):
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if meta.get("session_uuid") == session_uuid:
            return meta_file
    return None


def _refresh_ground_truth_if_changed(existing_meta_path: Path, incoming_meta: Dict[str, Any]) -> bool:
    existing_meta = json.loads(existing_meta_path.read_text(encoding="utf-8"))
    changed = any(existing_meta.get(k) != incoming_meta.get(k) for k in _GT_FIELDS)
    if not changed:
        return False

    for k in _GT_FIELDS:
        existing_meta[k] = incoming_meta.get(k)
    signal_ok = bool(existing_meta.get("signal_ok"))
    raw_vl = existing_meta.get("verified_label")
    usable = compute_usable_for(
        signal_ok=signal_ok,
        verified_label=normalize_verified_label(raw_vl if raw_vl is not None else "UNVERIFIED"),
        video_verified=bool(existing_meta.get("video_verified")),
        step_count_gt=existing_meta.get("step_count_gt"),
        fall_verified=bool(existing_meta.get("fall_verified")),
    )
    existing_meta["usable_for"] = usable
    existing_meta["usable_for_training"] = any(usable.values())
    existing_meta_path.write_text(json.dumps(existing_meta, indent=2, ensure_ascii=False), encoding="utf-8")

    stem = existing_meta_path.name.removesuffix("_meta.json")
    rep_path = existing_meta_path.parent / f"{stem}_quality_report.json"
    if rep_path.exists():
        rep = json.loads(rep_path.read_text(encoding="utf-8"))
        rep["usable_for"] = usable
        rep["usable_for_training"] = any(usable.values())
        rep_path.write_text(json.dumps(rep, indent=2, ensure_ascii=False), encoding="utf-8")
    return True


def import_session_dir(dataset_root: Path, src_dir: Path) -> Dict[str, Any]:
    """Import one Android session folder into dataset_root without overwriting existing UUID data."""
    meta_files = sorted(src_dir.glob("*_meta.json"))
    if not meta_files:
        raise FileNotFoundError(f"No *_meta.json in {src_dir}")
    src_meta_path = meta_files[0]
    meta = json.loads(src_meta_path.read_text(encoding="utf-8"))

    if meta.get("signal_quality") == "IN_PROGRESS":
        return {
            "status": "skipped_in_progress",
            "session_uuid": meta.get("session_uuid"),
            "stem": meta.get("stem"),
        }

    session_uuid = str(meta.get("session_uuid") or "").strip()
    if not session_uuid:
        raise ValueError(f"Missing session_uuid in {src_meta_path}")

    existing_meta_path = _find_existing_meta_by_uuid(dataset_root, session_uuid)
    if existing_meta_path is not None:
        gt_updated = _refresh_ground_truth_if_changed(existing_meta_path, meta)
        return {
            "status": "updated_ground_truth" if gt_updated else "skipped_duplicate",
            "session_uuid": session_uuid,
            "stem": meta.get("stem"),
            "target_dir": str(existing_meta_path.parent),
        }

    pid = _safe_token(meta.get("participant_id"), "P01")
    stem = _safe_token(meta.get("stem") or src_meta_path.name.removesuffix("_meta.json"), f"session_{session_uuid[:8]}")
    target_dir = dataset_root / pid / stem
    if target_dir.exists():
        target_dir = dataset_root / pid / f"{stem}_{session_uuid[:8]}"
    target_dir.mkdir(parents=True, exist_ok=True)

    src_bin = src_dir / str(meta.get("bin_file") or f"{stem}.bin")
    if not src_bin.exists():
        bins = list(src_dir.glob("*.bin"))
        if not bins:
            raise FileNotFoundError(f"Missing .bin file in {src_dir}")
        src_bin = bins[0]

    dst_bin = target_dir / f"{stem}.bin"
    dst_meta = target_dir / f"{stem}_meta.json"
    dst_report = target_dir / f"{stem}_quality_report.json"
    dst_csv = target_dir / f"{stem}.csv"

    shutil.copy2(src_bin, dst_bin)
    shutil.copy2(src_meta_path, dst_meta)

    report_files = sorted(src_dir.glob("*_quality_report.json"))
    if report_files:
        shutil.copy2(report_files[0], dst_report)

    src_csv = src_dir / f"{stem}.csv"
    if src_csv.exists() and src_csv.stat().st_size > 0:
        shutil.copy2(src_csv, dst_csv)
        with dst_csv.open("r", encoding="utf-8") as fp:
            csv_rows = max(0, sum(1 for _ in fp) - 1)
    else:
        odr_hz = int(meta.get("odr_hz") or 200)
        csv_rows = bin_to_csv(dst_bin, dst_csv, odr_hz=odr_hz)

    audit = analyze_csv_file(dst_csv, dst_meta)
    return {
        "status": "imported",
        "session_uuid": session_uuid,
        "participant_id": pid,
        "stem": stem,
        "csv_rows": csv_rows,
        "signal_quality": meta.get("signal_quality"),
        "audit_samples": audit.get("integrity", {}).get("samples_received", csv_rows),
        "target_dir": str(target_dir),
    }


def import_session_bundle_bytes(dataset_root: Path, zip_bytes: bytes) -> Dict[str, Any]:
    """Safely extract an Android session bundle ZIP and import it into dataset_root."""
    with tempfile.TemporaryDirectory(prefix="wc_bundle_") as tmp:
        tmp_root = Path(tmp)
        total_size = 0
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                total_size += member.file_size
                if total_size > MAX_BUNDLE_UNCOMPRESSED_BYTES:
                    raise ValueError("Bundle exceeds max uncompressed size limit")
                target = (tmp_root / member.filename).resolve()
                if tmp_root.resolve() not in target.parents:
                    raise ValueError(f"Unsafe zip entry path: {member.filename}")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member, "r") as src_fp, target.open("wb") as dst_fp:
                    shutil.copyfileobj(src_fp, dst_fp)

        meta_hits = sorted(tmp_root.rglob("*_meta.json"))
        if not meta_hits:
            raise ValueError("Bundle ZIP does not contain *_meta.json")
        return import_session_dir(dataset_root, meta_hits[0].parent)


def _resolve_adb_path(adb_bin: Optional[str]) -> str:
    if adb_bin:
        return adb_bin
    found = shutil.which("adb")
    if found:
        return found
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    candidate = Path(local_app_data) / "Android" / "Sdk" / "platform-tools" / "adb.exe"
    if candidate.exists():
        return str(candidate)
    raise FileNotFoundError("adb not found on PATH or %LOCALAPPDATA%\\Android\\Sdk\\platform-tools\\adb.exe")


def sync_android_adb(
    dataset_root: Path,
    adb_bin: Optional[str] = None,
    serial: Optional[str] = None,
) -> Dict[str, Any]:
    """Pull sessions from connected Android device over ADB and import into dataset_root."""
    adb = _resolve_adb_path(adb_bin)
    base_cmd = [adb] + (["-s", serial] if serial else [])
    subprocess.run(base_cmd + ["start-server"], check=True, capture_output=True, text=True)

    summary: Dict[str, Any] = {
        "imported": 0,
        "updated_ground_truth": 0,
        "skipped_duplicate": 0,
        "skipped_in_progress": 0,
        "errors": [],
        "sessions": [],
    }
    with tempfile.TemporaryDirectory(prefix="wc_adb_sync_") as tmp:
        pull_dest = Path(tmp)
        proc = subprocess.run(
            base_cmd + ["pull", ANDROID_SESSIONS_DEVICE_DIR, str(pull_dest)],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"adb pull failed: {(proc.stderr or proc.stdout).strip()}")

        meta_dirs = sorted({p.parent for p in pull_dest.rglob("*_meta.json")})
        for sdir in meta_dirs:
            try:
                res = import_session_dir(dataset_root, sdir)
                st = res["status"]
                if st in summary:
                    summary[st] += 1
                summary["sessions"].append(res)
            except Exception as exc:
                summary["errors"].append({"dir": sdir.name, "error": str(exc)})
    return summary
