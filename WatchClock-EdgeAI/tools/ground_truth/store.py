"""Persistence store for M08.2 sync state & M08.3 multi-segment Ground Truth annotations."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import threading
from typing import Any, Dict, List, Optional

from .video_imu_sync import (
    ImuSessionData,
    SyncProposal,
    build_decimated_imu_series,
    load_imu_session,
    propose_video_imu_sync,
)
from .video_pts import VideoMetadata, read_video_metadata
from .video_step_counter import detect_steps_from_video, propose_step_eval_window

VALID_GT_LABELS = ("HEEL", "FOREFOOT", "MIDFOOT", "UNCERTAIN", "TRANSITION", "INVALID", "PENDING")
TRAINABLE_FOOT_STRIKE_LABELS = {"HEEL", "FOREFOOT", "MIDFOOT"}
VALID_VERIFICATION_METHODS = ("PROTOCOL_LABEL", "PARTIAL_VIDEO_VERIFIED", "VIDEO_VERIFIED", "VIDEO_AI_REVIEWED")
VALID_VERIFICATION_SCOPES = ("UNSPECIFIED", "5_REP_CLIPS", "FULL_SEGMENT")
VALID_STEP_METHODS = (
    "META_UNVERIFIED",
    "VIDEO_AUTO_ESTIMATED",
    "VIDEO_MANUAL_COUNT",
    "VIDEO_VERIFIED",
    "VIDEO_AI_REVIEWED",
    "STEP_REVIEW_REQUIRED",
    "META_ORIGINAL",
    "VIDEO_RECOUNTED",
    "IMU_ASSISTED",
    "UNCERTAIN",
)
VERIFIED_STEP_METHODS = {"VIDEO_VERIFIED"}
VALID_STEP_SCOPES = ("UNKNOWN", "FULL_SESSION", "ACTIVE_SEGMENT", "STEADY_SEGMENT", "STD_60S_VIDEO_STEP", "CUSTOM_SEGMENT")

NATURAL_HOLD_TRIALS = {"T051", "T056", "T062"}
DRAFT_TRIALS = {"T050", "T057", "T064", "T066"}

ANNOTATION_CSV_COLUMNS = [
    "participant",
    "session_uuid",
    "trial",
    "stem",
    "video",
    "imu_start_s",
    "imu_end_s",
    "video_start_s",
    "video_end_s",
    "offset_s",
    "drift_s_per_s",
    "sync_confidence",
    "sync_method",
    "speed_kmh",
    "speed_source",
    "intended_label",
    "verified_label",
    "verification_method",
    "verification_scope",
    "segment_idx",
    "segment_count",
    "step_count_gt",
    "step_gt_start_s",
    "step_gt_end_s",
    "step_count_scope",
    "step_count_method",
    "video_step_estimate",
    "video_cadence_spm",
    "step_eval_duration_s",
    "clipping_acc_samples",
    "clipping_gyr_samples",
    "clipping_detail",
    "usable_foot_strike",
    "usable_step_counter",
    "usable_fall_detection",
    "dataset_group",
    "dataset_split_role",
    "notes",
]


def _dataset_group_for_trial(trial_id: str, intended: str, speed_kmh: Optional[float]) -> str:
    if trial_id in DRAFT_TRIALS:
        return "Draft (khong co video)"
    if trial_id in NATURAL_HOLD_TRIALS:
        return "Chay tu nhien (Holdout danh gia)"
    spd_i = int(round(speed_kmh or 0.0))
    if intended == "HEEL":
        return f"Heel {spd_i} km/h"
    if intended == "FOREFOOT":
        return f"Forefoot {spd_i} km/h"
    return f"{intended} {spd_i} km/h"


def _split_role_for_trial(trial_id: str) -> str:
    if trial_id in DRAFT_TRIALS:
        return "EXCLUDE_DRAFT"
    if trial_id in NATURAL_HOLD_TRIALS:
        return "NATURAL_HOLDOUT_EVAL"
    return "TRAIN_CANDIDATE_LOSO"


def _segment_clipping_counts(
    imu: Optional[ImuSessionData],
    imu_start_s: float,
    imu_end_s: float,
) -> tuple[int, int, str]:
    if imu is None:
        return 0, 0, ""
    mask = (imu.t_s >= float(imu_start_s)) & (imu.t_s <= float(imu_end_s))
    acc_c = int(sum(1 for v in (imu.acc_clip_mask & mask) if v))
    gyr_c = int(sum(1 for v in (imu.gyr_clip_mask & mask) if v))
    details: List[str] = []
    if acc_c > 0:
        details.append(f"ACC_CLIP={acc_c}")
    if gyr_c > 0:
        details.append(f"GYR_CLIP={gyr_c}")
    for ev in imu.acc_clip_events:
        details.append(f"session_acc[{ev['start_s']}-{ev['end_s']}s:{ev['count']}]")
    for ev in imu.gyr_clip_events:
        details.append(f"session_gyr[{ev['start_s']}-{ev['end_s']}s:{ev['count']}]")
    return acc_c, gyr_c, "; ".join(details) if details else "0_clip"


def _compute_segment_usability(
    trial_id: str,
    verified_label: str,
    verification_method: str,
    seg_acc_clip: int,
    seg_gyr_clip: int,
    step_count_gt: Optional[int],
    step_count_method: str,
    has_video: bool,
) -> Dict[str, bool]:
    if trial_id in DRAFT_TRIALS or not has_video:
        return {
            "foot_strike": False,
            "step_counter": False,
            "fall_detection": False,
        }

    is_vid_verified = verification_method in ("VIDEO_VERIFIED", "PARTIAL_VIDEO_VERIFIED", "VIDEO_AI_REVIEWED")
    clean_clip = (seg_acc_clip == 0 and seg_gyr_clip == 0)

    foot_strike_ok = (
        is_vid_verified
        and verified_label in TRAINABLE_FOOT_STRIKE_LABELS
        and clean_clip
    )
    # Require explicit video verification/recount + clean clipping; never auto-pass from metadata alone
    step_counter_ok = (
        step_count_gt is not None
        and int(step_count_gt) > 0
        and step_count_method in VERIFIED_STEP_METHODS
        and clean_clip
    )
    fall_detection_ok = clean_clip
    return {
        "foot_strike": foot_strike_ok,
        "step_counter": step_counter_ok,
        "fall_detection": fall_detection_ok,
    }


class GroundTruthStore:
    """Thread-safe persistence manager for M08.2/M08.3 annotations (never touches RAW IMU/videos)."""

    def __init__(self, dataset_root: Path, annotations_dir: Optional[Path] = None) -> None:
        self.dataset_root = Path(dataset_root)
        self.collected_dir = self.dataset_root / "collected"
        self.videos_dir = self.dataset_root / "videos"
        self.annotations_dir = Path(annotations_dir) if annotations_dir is not None else (self.dataset_root / "annotations")
        self.annotations_dir.mkdir(parents=True, exist_ok=True)

        self.manifest_path = self.annotations_dir / "video_manifest.csv"
        self.progress_path = self.annotations_dir / "gt_progress.json"
        self.annotations_csv_path = self.annotations_dir / "ground_truth_annotations.csv"
        self.sync_cache_path = self.annotations_dir / "sync_cache.json"

        self._lock = threading.Lock()
        self._manifest: Dict[str, Dict[str, str]] = {}
        self._imu_paths: Dict[str, tuple[Path, Path]] = {}
        self._imu_cache: Dict[str, ImuSessionData] = {}
        self._vmeta_cache: Dict[str, VideoMetadata] = {}
        self._sync_cache: Dict[str, Dict[str, Any]] = {}
        self._progress: Dict[str, Any] = {"schema_version": 1, "trials": {}}

        self._index_dataset()
        self._load_sync_cache()
        self._load_or_seed_progress()

    def _index_dataset(self) -> None:
        if self.manifest_path.exists():
            with self.manifest_path.open("r", encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    tid = row["trial_id"].strip()
                    self._manifest[tid] = row

        for meta_p in sorted(self.collected_dir.glob("**/*_meta.json")):
            stem = meta_p.name[:-len("_meta.json")]
            csv_p = meta_p.with_name(f"{stem}.csv")
            if not csv_p.exists():
                continue
            try:
                meta = json.loads(meta_p.read_text(encoding="utf-8"))
                tnum = int(meta.get("trial_id") or 0)
                tid = f"T{tnum:03d}" if tnum > 0 else stem[:4]
                self._imu_paths[tid] = (csv_p, meta_p)
            except Exception:
                continue

    def _load_sync_cache(self) -> None:
        if self.sync_cache_path.exists():
            try:
                self._sync_cache = json.loads(self.sync_cache_path.read_text(encoding="utf-8"))
            except Exception:
                self._sync_cache = {}

    def _save_sync_cache(self) -> None:
        self.sync_cache_path.write_text(
            json.dumps(self._sync_cache, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def get_imu(self, trial_id: str) -> Optional[ImuSessionData]:
        if trial_id in self._imu_cache:
            return self._imu_cache[trial_id]
        paths = self._imu_paths.get(trial_id)
        if not paths:
            return None
        imu = load_imu_session(paths[0], paths[1])
        self._imu_cache[trial_id] = imu
        return imu

    def get_video_path(self, trial_id: str) -> Optional[Path]:
        m = self._manifest.get(trial_id, {})
        rel = (m.get("video_rel_path") or "").strip()
        if not rel:
            return None
        p = self.videos_dir / Path(rel.replace("\\", "/"))
        return p if p.exists() else None

    def get_video_meta(self, trial_id: str) -> Optional[VideoMetadata]:
        if trial_id in self._vmeta_cache:
            return self._vmeta_cache[trial_id]
        vp = self.get_video_path(trial_id)
        if vp is None:
            return None
        vmeta = read_video_metadata(vp)
        self._vmeta_cache[trial_id] = vmeta
        return vmeta

    def compute_or_get_sync_proposal(self, trial_id: str, force_recompute: bool = False) -> Optional[Dict[str, Any]]:
        if not force_recompute and trial_id in self._sync_cache:
            return self._sync_cache[trial_id]
        imu = self.get_imu(trial_id)
        if imu is None:
            return None
        vp = self.get_video_path(trial_id)
        mrow = self._manifest.get(trial_id, {})
        prop: SyncProposal = propose_video_imu_sync(imu, vp, mrow, compute_video_motion=(vp is not None))
        d = {
            "trial_id": prop.trial_id,
            "imu_start_s": prop.imu_start_s,
            "imu_end_s": prop.imu_end_s,
            "video_start_s": prop.video_start_s,
            "video_end_s": prop.video_end_s,
            "offset_s": prop.offset_s,
            "drift_s_per_s": prop.drift_s_per_s,
            "sync_confidence": prop.sync_confidence,
            "sync_method": prop.sync_method,
            "imu_active_start_s": prop.imu_active_start_s,
            "imu_active_end_s": prop.imu_active_end_s,
            "video_gait_onset_s": prop.video_gait_onset_s,
            "video_gait_offset_s": prop.video_gait_offset_s,
            "excluded_clip_ranges_s": prop.excluded_clip_ranges_s,
            "rep_clips_pct": prop.rep_clips_pct,
            "cadence_hz": prop.cadence_hz,
            "estimated_steps_steady": prop.estimated_steps_steady,
            "estimated_steps_active": prop.estimated_steps_active,
            "estimated_steps_full": prop.estimated_steps_full,
            "notes": prop.notes,
        }
        self._sync_cache[trial_id] = d
        self._save_sync_cache()
        return d

    def _default_trial_entry(self, trial_id: str) -> Dict[str, Any]:
        mrow = self._manifest.get(trial_id, {})
        imu = self.get_imu(trial_id)
        meta = imu.meta if imu is not None else {}
        vp = self.get_video_path(trial_id)

        eff_speed_str = (mrow.get("effective_speed_kmh") or "").strip()
        if eff_speed_str:
            speed_kmh = float(eff_speed_str)
            speed_source = mrow.get("speed_correction_source") or "META_ORIGINAL"
        elif meta.get("running_speed_kmh") is not None:
            speed_kmh = float(meta["running_speed_kmh"])
            speed_source = "META_ORIGINAL"
        else:
            speed_kmh = None
            speed_source = "UNKNOWN"

        intended = (mrow.get("intended_foot_strike") or meta.get("intended_foot_strike") or "UNKNOWN").upper()
        prop = self.compute_or_get_sync_proposal(trial_id) if imu is not None else None
        has_video = vp is not None

        if has_video and prop is not None:
            segments = [{
                "segment_idx": 1,
                "imu_start_s": prop["imu_start_s"],
                "imu_end_s": prop["imu_end_s"],
                "video_start_s": prop["video_start_s"],
                "video_end_s": prop["video_end_s"],
                "verified_label": "PENDING",
                "verification_method": "PROTOCOL_LABEL",
                "verification_scope": "UNSPECIFIED",
                "notes": "De xuat doan chay on dinh (cho xac minh video; khong tu gan nhan tu IMU/filename)",
            }]
        else:
            segments = []

        raw_step = meta.get("step_count_gt")
        step_val = int(raw_step) if raw_step is not None else None
        step_method = "META_UNVERIFIED" if step_val is not None else "UNCERTAIN"
        step_start_s = 0.0
        step_end_s = round(imu.duration_s, 2) if imu is not None else 0.0
        step_scope = "FULL_SESSION" if step_val is not None else "UNKNOWN"

        return {
            "trial_id": trial_id,
            "participant": mrow.get("participant_id") or meta.get("participant_id") or "",
            "session_uuid": meta.get("session_uuid") or "",
            "stem": mrow.get("imu_stem") or (imu.stem if imu else ""),
            "video": (mrow.get("video_rel_path") or "").replace("\\", "/"),
            "has_video": has_video,
            "speed_kmh": speed_kmh,
            "speed_source": speed_source,
            "intended_label": intended,
            "offset_s": prop["offset_s"] if prop else 0.0,
            "drift_s_per_s": prop["drift_s_per_s"] if prop else 0.0,
            "sync_confidence": prop["sync_confidence"] if prop else "NO_VIDEO",
            "sync_method": prop["sync_method"] if prop else "NONE",
            "step_count_gt": step_val,
            "step_gt_start_s": step_start_s,
            "step_gt_end_s": step_end_s,
            "step_count_scope": step_scope,
            "step_count_method": step_method,
            "video_step_estimate": None,
            "video_cadence_spm": None,
            "step_eval_duration_s": 0.0,
            "video_step_events_s": [],
            "step_verified_events_s": [],
            "video_step_roi": None,
            "video_step_confidence": "",
            "manual_rotation_deg": 0,
            "trial_notes": str(meta.get("notes") or ""),
            "updated_at": "",
            "segments": segments,
        }

    def _load_or_seed_progress(self) -> None:
        if self.progress_path.exists():
            try:
                loaded = json.loads(self.progress_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("trials"), dict):
                    self._progress = loaded
            except Exception:
                self._progress = {"schema_version": 1, "trials": {}}

        trials_dict: Dict[str, Dict[str, Any]] = self._progress.setdefault("trials", {})
        ordered_ids = sorted(set(self._manifest.keys()) | set(self._imu_paths.keys()))
        # Focus T050-T068 manifest trials cleanly in order
        manifest_ids = sorted(self._manifest.keys()) if self._manifest else ordered_ids
        changed = False
        for tid in manifest_ids:
            if tid not in trials_dict:
                trials_dict[tid] = self._default_trial_entry(tid)
                changed = True
            else:
                # Migrate missing schema keys safely without overwriting any saved user annotation
                entry = trials_dict[tid]
                imu = self.get_imu(tid)
                if "step_gt_start_s" not in entry:
                    entry["step_gt_start_s"] = 0.0
                    changed = True
                if "step_gt_end_s" not in entry:
                    entry["step_gt_end_s"] = round(imu.duration_s, 2) if imu is not None else 0.0
                    changed = True
                if "step_count_scope" not in entry:
                    entry["step_count_scope"] = "FULL_SESSION" if entry.get("step_count_gt") is not None else "UNKNOWN"
                    changed = True
                if not entry.get("updated_at") and entry.get("step_count_method") == "META_ORIGINAL":
                    entry["step_count_method"] = "META_UNVERIFIED"
                    changed = True
                for mk, mv in (
                    ("video_step_estimate", None),
                    ("video_cadence_spm", None),
                    ("step_eval_duration_s", 0.0),
                    ("video_step_events_s", []),
                    ("step_verified_events_s", []),
                    ("video_step_roi", None),
                    ("video_step_confidence", ""),
                ):
                    if mk not in entry:
                        entry[mk] = mv
                        changed = True
                for s in entry.get("segments") or []:
                    if "verification_scope" not in s:
                        s["verification_scope"] = "UNSPECIFIED"
                        changed = True

                # Propagate speed correction T053 if manifest updated without clobbering user annotations
                mrow = self._manifest.get(tid, {})
                if mrow.get("speed_correction_source") == "USER_CONFIRMED" and mrow.get("effective_speed_kmh"):
                    eff = float(mrow["effective_speed_kmh"])
                    if entry.get("speed_kmh") != eff or entry.get("speed_source") != "USER_CONFIRMED":
                        entry["speed_kmh"] = eff
                        entry["speed_source"] = "USER_CONFIRMED"
                        changed = True

        if changed or not self.annotations_csv_path.exists():
            self._write_all_locked()

    def _write_all_locked(self) -> None:
        self.progress_path.write_text(
            json.dumps(self._progress, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        rows: List[Dict[str, Any]] = []
        trials_dict: Dict[str, Dict[str, Any]] = self._progress.get("trials", {})
        for tid in sorted(trials_dict.keys()):
            entry = trials_dict[tid]
            imu = self.get_imu(tid)
            has_video = bool(entry.get("has_video"))
            intended = str(entry.get("intended_label") or "UNKNOWN")
            speed_kmh = entry.get("speed_kmh")
            dgroup = _dataset_group_for_trial(tid, intended, speed_kmh)
            drole = _split_role_for_trial(tid)
            segs = entry.get("segments") or []

            if not segs:
                acc_c, gyr_c, c_det = _segment_clipping_counts(imu, 0.0, imu.duration_s if imu else 0.0)
                usable = _compute_segment_usability(
                    tid,
                    "INVALID" if tid in DRAFT_TRIALS else "PENDING",
                    "PROTOCOL_LABEL",
                    acc_c,
                    gyr_c,
                    entry.get("step_count_gt"),
                    str(entry.get("step_count_method") or "META_UNVERIFIED"),
                    has_video,
                )
                rows.append({
                    "participant": entry.get("participant", ""),
                    "session_uuid": entry.get("session_uuid", ""),
                    "trial": tid,
                    "stem": entry.get("stem", ""),
                    "video": entry.get("video", ""),
                    "imu_start_s": 0.0,
                    "imu_end_s": round(imu.duration_s, 3) if imu else 0.0,
                    "video_start_s": 0.0,
                    "video_end_s": 0.0,
                    "offset_s": entry.get("offset_s", 0.0),
                    "drift_s_per_s": entry.get("drift_s_per_s", 0.0),
                    "sync_confidence": entry.get("sync_confidence", "NO_VIDEO"),
                    "sync_method": entry.get("sync_method", "NONE"),
                    "speed_kmh": speed_kmh if speed_kmh is not None else "",
                    "speed_source": entry.get("speed_source", "META_ORIGINAL"),
                    "intended_label": intended,
                    "verified_label": "INVALID" if tid in DRAFT_TRIALS else "PENDING",
                    "verification_method": "PROTOCOL_LABEL",
                    "verification_scope": "UNSPECIFIED",
                    "segment_idx": 0,
                    "segment_count": 0,
                    "step_count_gt": entry.get("step_count_gt") if entry.get("step_count_gt") is not None else "",
                    "step_gt_start_s": entry.get("step_gt_start_s", 0.0),
                    "step_gt_end_s": entry.get("step_gt_end_s", 0.0),
                    "step_count_scope": entry.get("step_count_scope", "UNKNOWN"),
                    "step_count_method": entry.get("step_count_method", ""),
                    "video_step_estimate": entry.get("video_step_estimate") if entry.get("video_step_estimate") is not None else "",
                    "video_cadence_spm": entry.get("video_cadence_spm") if entry.get("video_cadence_spm") is not None else "",
                    "step_eval_duration_s": entry.get("step_eval_duration_s", 0.0),
                    "clipping_acc_samples": acc_c,
                    "clipping_gyr_samples": gyr_c,
                    "clipping_detail": c_det,
                    "usable_foot_strike": usable["foot_strike"],
                    "usable_step_counter": usable["step_counter"],
                    "usable_fall_detection": usable["fall_detection"],
                    "dataset_group": dgroup,
                    "dataset_split_role": drole,
                    "notes": entry.get("trial_notes", ""),
                })
                continue

            for idx, seg in enumerate(segs, start=1):
                i_s = float(seg.get("imu_start_s", 0.0))
                i_e = float(seg.get("imu_end_s", 0.0))
                v_s = float(seg.get("video_start_s", 0.0))
                v_e = float(seg.get("video_end_s", 0.0))
                v_lbl = str(seg.get("verified_label") or "PENDING").upper()
                v_meth = str(seg.get("verification_method") or "PROTOCOL_LABEL").upper()
                v_scope = str(seg.get("verification_scope") or "UNSPECIFIED").upper()
                acc_c, gyr_c, c_det = _segment_clipping_counts(imu, i_s, i_e)
                usable = _compute_segment_usability(
                    tid,
                    v_lbl,
                    v_meth,
                    acc_c,
                    gyr_c,
                    entry.get("step_count_gt"),
                    str(entry.get("step_count_method") or "META_UNVERIFIED"),
                    has_video,
                )
                rows.append({
                    "participant": entry.get("participant", ""),
                    "session_uuid": entry.get("session_uuid", ""),
                    "trial": tid,
                    "stem": entry.get("stem", ""),
                    "video": entry.get("video", ""),
                    "imu_start_s": round(i_s, 3),
                    "imu_end_s": round(i_e, 3),
                    "video_start_s": round(v_s, 3),
                    "video_end_s": round(v_e, 3),
                    "offset_s": round(float(entry.get("offset_s", 0.0)), 3),
                    "drift_s_per_s": round(float(entry.get("drift_s_per_s", 0.0)), 6),
                    "sync_confidence": entry.get("sync_confidence", ""),
                    "sync_method": entry.get("sync_method", ""),
                    "speed_kmh": speed_kmh if speed_kmh is not None else "",
                    "speed_source": entry.get("speed_source", "META_ORIGINAL"),
                    "intended_label": intended,
                    "verified_label": v_lbl,
                    "verification_method": v_meth,
                    "verification_scope": v_scope,
                    "segment_idx": idx,
                    "segment_count": len(segs),
                    "step_count_gt": entry.get("step_count_gt") if entry.get("step_count_gt") is not None else "",
                    "step_gt_start_s": entry.get("step_gt_start_s", 0.0),
                    "step_gt_end_s": entry.get("step_gt_end_s", 0.0),
                    "step_count_scope": entry.get("step_count_scope", "UNKNOWN"),
                    "step_count_method": entry.get("step_count_method", ""),
                    "video_step_estimate": entry.get("video_step_estimate") if entry.get("video_step_estimate") is not None else "",
                    "video_cadence_spm": entry.get("video_cadence_spm") if entry.get("video_cadence_spm") is not None else "",
                    "step_eval_duration_s": entry.get("step_eval_duration_s", 0.0),
                    "clipping_acc_samples": acc_c,
                    "clipping_gyr_samples": gyr_c,
                    "clipping_detail": c_det,
                    "usable_foot_strike": usable["foot_strike"],
                    "usable_step_counter": usable["step_counter"],
                    "usable_fall_detection": usable["fall_detection"],
                    "dataset_group": dgroup,
                    "dataset_split_role": drole,
                    "notes": seg.get("notes") or entry.get("trial_notes") or "",
                })

        with self.annotations_csv_path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=ANNOTATION_CSV_COLUMNS)
            w.writeheader()
            w.writerows(rows)

    def list_trials(self) -> List[Dict[str, Any]]:
        with self._lock:
            out: List[Dict[str, Any]] = []
            trials_dict = self._progress.get("trials", {})
            for tid in sorted(trials_dict.keys()):
                e = trials_dict[tid]
                segs = e.get("segments") or []
                methods = {s.get("verification_method", "PROTOCOL_LABEL") for s in segs}
                labels = [s.get("verified_label", "PENDING") for s in segs if s.get("verified_label") != "INVALID"]
                if not e.get("has_video"):
                    status = "DRAFT_NO_VIDEO"
                elif "VIDEO_VERIFIED" in methods and any(l in TRAINABLE_FOOT_STRIKE_LABELS | {"UNCERTAIN"} for l in labels):
                    status = "VIDEO_VERIFIED"
                elif "VIDEO_AI_REVIEWED" in methods and any(l in TRAINABLE_FOOT_STRIKE_LABELS | {"UNCERTAIN"} for l in labels):
                    status = "VIDEO_AI_REVIEWED"
                elif "PARTIAL_VIDEO_VERIFIED" in methods:
                    status = "PARTIAL_VIDEO_VERIFIED"
                else:
                    status = "PROTOCOL_LABEL"
                out.append({
                    "trial_id": tid,
                    "participant": e.get("participant", ""),
                    "has_video": bool(e.get("has_video")),
                    "video": e.get("video", ""),
                    "intended_label": e.get("intended_label", "UNKNOWN"),
                    "speed_kmh": e.get("speed_kmh"),
                    "speed_source": e.get("speed_source", ""),
                    "dataset_group": _dataset_group_for_trial(tid, str(e.get("intended_label", "")), e.get("speed_kmh")),
                    "dataset_split_role": _split_role_for_trial(tid),
                    "status": status,
                    "segment_count": len(segs),
                    "labels": labels,
                    "step_count_gt": e.get("step_count_gt"),
                    "step_count_method": e.get("step_count_method", ""),
                    "sync_confidence": e.get("sync_confidence", ""),
                    "updated_at": e.get("updated_at", ""),
                })
            return out

    def get_trial_detail(self, trial_id: str) -> Dict[str, Any]:
        with self._lock:
            trials_dict = self._progress.get("trials", {})
            if trial_id not in trials_dict:
                raise KeyError(f"Unknown trial: {trial_id}")
            entry = json.loads(json.dumps(trials_dict[trial_id]))

        imu = self.get_imu(trial_id)
        vmeta = self.get_video_meta(trial_id)
        prop = self.compute_or_get_sync_proposal(trial_id)
        series = build_decimated_imu_series(imu, target_hz=20.0) if imu is not None else None

        # Compute dynamic representative clip frame indices under current saved offset/drift & segment[0]
        rep_clips = []
        step_eval_win = None
        if vmeta is not None and entry.get("segments"):
            seg0 = entry["segments"][0]
            i_s = float(seg0.get("imu_start_s", 0.0))
            i_e = float(seg0.get("imu_end_s", 0.0))
            off = float(entry.get("offset_s", 0.0))
            drf = float(entry.get("drift_s_per_s", 0.0))
            span = max(0.1, i_e - i_s)
            for pct in (10, 30, 50, 70, 90):
                t_i = i_s + (pct / 100.0) * span
                t_v = max(0.0, min(vmeta.duration_s, (t_i - off) / max(0.5, 1.0 + drf)))
                fi = vmeta.nearest_frame(t_v)
                rep_clips.append({
                    "pct": pct,
                    "t_imu_s": round(t_i, 3),
                    "t_video_s": round(vmeta.pts_at(fi), 3),
                    "frame_idx": int(fi),
                })
            if imu is not None and prop is not None:
                w = propose_step_eval_window(
                    i_s,
                    i_e,
                    off,
                    drf,
                    imu.duration_s,
                    vmeta.duration_s,
                    prop.get("excluded_clip_ranges_s"),
                    target_duration_s=60.0,
                )
                step_eval_win = {
                    "imu_start_s": w.imu_start_s,
                    "imu_end_s": w.imu_end_s,
                    "video_start_s": w.video_start_s,
                    "video_end_s": w.video_end_s,
                    "duration_s": w.duration_s,
                    "clipped_by_duration": w.clipped_by_duration,
                    "note": w.note,
                }

        return {
            "annotation": entry,
            "dataset_group": _dataset_group_for_trial(trial_id, str(entry.get("intended_label", "")), entry.get("speed_kmh")),
            "dataset_split_role": _split_role_for_trial(trial_id),
            "proposal": prop,
            "step_eval_window": step_eval_win,
            "rep_clips_pct": rep_clips,
            "video_meta": {
                "duration_s": vmeta.duration_s,
                "fps_mean": vmeta.fps_mean,
                "fps_min": vmeta.fps_min,
                "fps_max": vmeta.fps_max,
                "vfr": vmeta.vfr,
                "frame_count": vmeta.frame_count,
                "width": vmeta.width,
                "height": vmeta.height,
                "rotation_deg": vmeta.rotation_deg,
                "video_start_local": vmeta.video_start_local,
                "pts_source": vmeta.pts_source,
            } if vmeta is not None else None,
            "imu_series": series,
            "imu_meta_summary": {
                "odr_hz": imu.odr_hz,
                "duration_s": imu.duration_s,
                "samples": int(len(imu.t_s)),
                "acc_clip_total": int(sum(1 for v in imu.acc_clip_mask if v)),
                "gyr_clip_total": int(sum(1 for v in imu.gyr_clip_mask if v)),
                "ts_invalid_total": int(sum(1 for v in imu.timestamp_valid if v == 0)),
                "notes_original": imu.meta.get("notes", ""),
                "speed_original": imu.meta.get("running_speed_kmh"),
                "step_count_gt_original": imu.meta.get("step_count_gt"),
            } if imu is not None else None,
        }

    def save_trial_annotation(self, trial_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            trials_dict = self._progress.get("trials", {})
            if trial_id not in trials_dict:
                raise KeyError(f"Unknown trial: {trial_id}")
            entry = trials_dict[trial_id]
            imu = self.get_imu(trial_id)
            vmeta = self.get_video_meta(trial_id)

            offset_s = float(payload.get("offset_s", entry.get("offset_s", 0.0)))
            drift_s_per_s = float(payload.get("drift_s_per_s", entry.get("drift_s_per_s", 0.0)))
            sync_confidence = str(payload.get("sync_confidence") or entry.get("sync_confidence") or "SEGMENT_MED")
            sync_method = str(payload.get("sync_method") or entry.get("sync_method") or "MANUAL_ADJUSTED")

            raw_segs = payload.get("segments")
            if not isinstance(raw_segs, list):
                raise ValueError("segments must be a list")

            cleaned_segs: List[Dict[str, Any]] = []
            for idx, s in enumerate(raw_segs, start=1):
                lbl = str(s.get("verified_label") or "PENDING").strip().upper()
                if lbl not in VALID_GT_LABELS:
                    raise ValueError(f"Invalid verified_label: {lbl}")
                meth = str(s.get("verification_method") or "PROTOCOL_LABEL").strip().upper()
                if meth not in VALID_VERIFICATION_METHODS:
                    raise ValueError(f"Invalid verification_method: {meth}")
                vscope = str(s.get("verification_scope") or "UNSPECIFIED").strip().upper()
                if vscope not in VALID_VERIFICATION_SCOPES:
                    raise ValueError(f"Invalid verification_scope: {vscope}")

                # Enforce consistency between video_start/video_end and imu_start/imu_end using offset/drift
                scale = max(0.5, 1.0 + drift_s_per_s)
                if "video_start_s" in s and "video_end_s" in s and s.get("anchor_domain", "video") == "video":
                    v_s = max(0.0, float(s["video_start_s"]))
                    v_e = max(v_s, float(s["video_end_s"]))
                    if vmeta is not None:
                        v_s = min(v_s, vmeta.duration_s)
                        v_e = min(v_e, vmeta.duration_s)
                    i_s = max(0.0, v_s * scale + offset_s)
                    i_e = max(i_s, v_e * scale + offset_s)
                else:
                    i_s = max(0.0, float(s.get("imu_start_s", 0.0)))
                    i_e = max(i_s, float(s.get("imu_end_s", i_s)))
                    v_s = max(0.0, (i_s - offset_s) / scale)
                    v_e = max(v_s, (i_e - offset_s) / scale)

                if imu is not None:
                    i_s = min(i_s, imu.duration_s)
                    i_e = min(i_e, imu.duration_s)

                cleaned_segs.append({
                    "segment_idx": idx,
                    "imu_start_s": round(i_s, 3),
                    "imu_end_s": round(i_e, 3),
                    "video_start_s": round(v_s, 3),
                    "video_end_s": round(v_e, 3),
                    "verified_label": lbl,
                    "verification_method": meth,
                    "verification_scope": vscope,
                    "notes": str(s.get("notes") or "")[:300],
                })

            step_gt = payload.get("step_count_gt", entry.get("step_count_gt"))
            if step_gt == "" or step_gt is None:
                step_gt_val = None
            else:
                step_gt_val = max(0, int(step_gt))
            step_method = str(payload.get("step_count_method") or entry.get("step_count_method") or "META_UNVERIFIED").upper()
            if step_method not in VALID_STEP_METHODS:
                raise ValueError(f"Invalid step_count_method: {step_method}")
            step_scope = str(payload.get("step_count_scope") or entry.get("step_count_scope") or "FULL_SESSION").upper()
            if step_scope not in VALID_STEP_SCOPES:
                raise ValueError(f"Invalid step_count_scope: {step_scope}")
            s_gs = max(0.0, float(payload.get("step_gt_start_s", entry.get("step_gt_start_s", 0.0))))
            s_ge = max(s_gs, float(payload.get("step_gt_end_s", entry.get("step_gt_end_s", imu.duration_s if imu else s_gs))))
            if imu is not None:
                s_ge = min(s_ge, imu.duration_s)

            entry["offset_s"] = round(offset_s, 3)
            entry["drift_s_per_s"] = round(drift_s_per_s, 6)
            entry["sync_confidence"] = sync_confidence
            entry["sync_method"] = sync_method
            entry["step_count_gt"] = step_gt_val
            entry["step_gt_start_s"] = round(s_gs, 3)
            entry["step_gt_end_s"] = round(s_ge, 3)
            entry["step_count_scope"] = step_scope
            entry["step_count_method"] = step_method
            if "step_verified_events_s" in payload and isinstance(payload["step_verified_events_s"], list):
                entry["step_verified_events_s"] = sorted(
                    round(float(x), 3) for x in payload["step_verified_events_s"] if float(x) >= 0.0
                )
            if payload.get("step_eval_duration_s") is not None:
                entry["step_eval_duration_s"] = round(float(payload["step_eval_duration_s"]), 3)
            entry["manual_rotation_deg"] = int(payload.get("manual_rotation_deg", entry.get("manual_rotation_deg", 0))) % 360
            entry["trial_notes"] = str(payload.get("trial_notes", entry.get("trial_notes", "")))[:500]
            entry["segments"] = cleaned_segs
            entry["updated_at"] = datetime.now(timezone.utc).isoformat()

            self._write_all_locked()
            return json.loads(json.dumps(entry))

    def run_video_step_detection(
        self,
        trial_id: str,
        video_start_s: Optional[float] = None,
        video_end_s: Optional[float] = None,
        roi_norm: Optional[tuple[float, float, float, float]] = None,
    ) -> Dict[str, Any]:
        """Run independent OpenCV foot-ROI step detection without auto-marking VIDEO_VERIFIED."""
        vp = self.get_video_path(trial_id)
        vmeta = self.get_video_meta(trial_id)
        imu = self.get_imu(trial_id)
        if vp is None or vmeta is None or imu is None:
            raise FileNotFoundError(f"Video/IMU missing for {trial_id}")

        with self._lock:
            entry = self._progress["trials"][trial_id]
            off = float(entry.get("offset_s", 0.0))
            drf = float(entry.get("drift_s_per_s", 0.0))
            segs = entry.get("segments") or []
            i_s = float(segs[0]["imu_start_s"]) if segs else 0.0
            i_e = float(segs[0]["imu_end_s"]) if segs else imu.duration_s

        prop = self.compute_or_get_sync_proposal(trial_id)
        if video_start_s is None or video_end_s is None:
            win = propose_step_eval_window(
                i_s,
                i_e,
                off,
                drf,
                imu.duration_s,
                vmeta.duration_s,
                prop.get("excluded_clip_ranges_s") if prop else None,
                target_duration_s=60.0,
            )
            vs, ve = win.video_start_s, win.video_end_s
            is_s, is_e = win.imu_start_s, win.imu_end_s
        else:
            vs = max(0.0, float(video_start_s))
            ve = min(vmeta.duration_s, max(vs + 0.5, float(video_end_s)))
            scale = max(0.5, 1.0 + drf)
            is_s = round(max(0.0, vs * scale + off), 3)
            is_e = round(min(imu.duration_s, ve * scale + off), 3)

        res = detect_steps_from_video(
            vp,
            vmeta,
            video_start_s=vs,
            video_end_s=ve,
            offset_s=off,
            drift_s_per_s=drf,
            roi_norm=roi_norm,
        )

        with self._lock:
            entry = self._progress["trials"][trial_id]
            entry["video_step_estimate"] = res["step_count_video"]
            entry["video_cadence_spm"] = res["cadence_video_spm"]
            entry["step_eval_duration_s"] = res["duration_s"]
            entry["video_step_events_s"] = res["step_times_video_s"]
            entry["video_step_roi"] = res["roi_norm"]
            entry["video_step_confidence"] = res["confidence"]
            # Populate editable step_verified_events_s ONLY if user hasn't manually verified/edited yet
            if entry.get("step_count_method") != "VIDEO_VERIFIED" and not entry.get("step_verified_events_s"):
                entry["step_verified_events_s"] = list(res["step_times_video_s"])
            if entry.get("step_count_method") in ("META_UNVERIFIED", "META_ORIGINAL", "UNCERTAIN"):
                entry["step_count_method"] = "VIDEO_AUTO_ESTIMATED"
                entry["step_gt_start_s"] = is_s
                entry["step_gt_end_s"] = is_e
                entry["step_count_scope"] = "STD_60S_VIDEO_STEP"
            self._write_all_locked()

        res["imu_start_s"] = is_s
        res["imu_end_s"] = is_e
        return res
