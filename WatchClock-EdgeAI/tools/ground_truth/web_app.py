"""FastAPI router & standalone app for M08.3 Video-IMU Ground Truth Verification Tool."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Dict, Generator, Optional

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .store import GroundTruthStore
from .video_imu_sync import estimate_steps_imu
from .video_pts import InMemoryFrameStreamer

STATIC_HTML = Path(__file__).resolve().parent / "static" / "annotator.html"
STEP_BLIND_HTML = Path(__file__).resolve().parent / "static" / "step_blind.html"
_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")


class StepBlindSubmitRequest(BaseModel):
    trial: str = Field(..., min_length=2, max_length=16)
    manual_gt_steps_30s: int = Field(..., ge=0, le=2000)


class SaveAnnotationRequest(BaseModel):
    offset_s: float = Field(default=0.0, ge=-600.0, le=600.0)
    drift_s_per_s: float = Field(default=0.0, ge=-0.05, le=0.05)
    sync_confidence: str = Field(default="SEGMENT_MED", max_length=32)
    sync_method: str = Field(default="MANUAL_ADJUSTED", max_length=64)
    step_count_gt: Optional[int] = Field(default=None, ge=0, le=1000000)
    step_gt_start_s: float = Field(default=0.0, ge=0.0, le=36000.0)
    step_gt_end_s: float = Field(default=0.0, ge=0.0, le=36000.0)
    step_count_scope: str = Field(default="FULL_SESSION", max_length=32)
    step_count_method: str = Field(default="META_UNVERIFIED", max_length=32)
    step_eval_duration_s: Optional[float] = Field(default=None, ge=0.0, le=36000.0)
    step_verified_events_s: Optional[list[float]] = None
    manual_rotation_deg: int = Field(default=0, ge=0, le=359)
    trial_notes: str = Field(default="", max_length=500)
    segments: list[Dict[str, Any]] = Field(default_factory=list)


class VideoStepDetectRequest(BaseModel):
    video_start_s: Optional[float] = Field(default=None, ge=0.0)
    video_end_s: Optional[float] = Field(default=None, ge=0.0)
    roi_norm: Optional[tuple[float, float, float, float]] = None


def _file_chunk_iter(path: Path, start: int, end: int, chunk_size: int = 262144) -> Generator[bytes, None, None]:
    with path.open("rb") as f:
        f.seek(start)
        remaining = end - start + 1
        while remaining > 0:
            chunk = f.read(min(chunk_size, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def _build_range_video_response(request: Request, video_path: Path) -> Response:
    file_size = video_path.stat().st_size
    range_hdr = request.headers.get("range")
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
    }
    if range_hdr:
        m = _RANGE_RE.match(range_hdr.strip())
        if not m:
            raise HTTPException(status_code=416, detail="Invalid Range header")
        s_str, e_str = m.group(1), m.group(2)
        start = int(s_str) if s_str else max(0, file_size - int(e_str or 0))
        end = int(e_str) if (s_str and e_str) else file_size - 1
        start = max(0, min(start, file_size - 1))
        end = max(start, min(end, file_size - 1))
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
        headers["Content-Length"] = str(end - start + 1)
        return StreamingResponse(
            _file_chunk_iter(video_path, start, end),
            status_code=206,
            media_type="video/quicktime",
            headers=headers,
        )
    headers["Content-Length"] = str(file_size)
    return StreamingResponse(
        _file_chunk_iter(video_path, 0, file_size - 1),
        status_code=200,
        media_type="video/quicktime",
        headers=headers,
    )


def create_gt_router(
    store: GroundTruthStore,
    frame_streamer: Optional[InMemoryFrameStreamer] = None,
) -> APIRouter:
    streamer = frame_streamer or InMemoryFrameStreamer()
    router = APIRouter(tags=["ground_truth"])

    @router.get("/gt", response_class=HTMLResponse)
    async def gt_index() -> HTMLResponse:
        if not STATIC_HTML.exists():
            raise HTTPException(status_code=500, detail="Annotator UI missing")
        return HTMLResponse(STATIC_HTML.read_text(encoding="utf-8"))

    @router.get("/api/gt/trials")
    async def gt_list_trials() -> Dict[str, Any]:
        trials = store.list_trials()
        return {
            "trials": trials,
            "csv_path": str(store.annotations_csv_path),
            "progress_path": str(store.progress_path),
        }

    @router.get("/api/gt/trials/{trial_id}")
    async def gt_get_trial(trial_id: str) -> Dict[str, Any]:
        try:
            return store.get_trial_detail(trial_id.upper())
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/api/gt/trials/{trial_id}/auto_sync")
    async def gt_recompute_sync(trial_id: str) -> Dict[str, Any]:
        tid = trial_id.upper()
        prop = store.compute_or_get_sync_proposal(tid, force_recompute=True)
        if prop is None:
            raise HTTPException(status_code=404, detail=f"Trial not found: {tid}")
        return {"proposal": prop}

    @router.get("/api/gt/trials/{trial_id}/steps_assist")
    async def gt_steps_assist(
        trial_id: str,
        t_start_s: float = Query(default=0.0, ge=0.0),
        t_end_s: float = Query(default=120.0, ge=0.0),
    ) -> Dict[str, Any]:
        imu = store.get_imu(trial_id.upper())
        if imu is None:
            raise HTTPException(status_code=404, detail=f"Trial IMU not found: {trial_id}")
        return estimate_steps_imu(imu, t_start_s=t_start_s, t_end_s=min(imu.duration_s, t_end_s))

    @router.post("/api/gt/trials/{trial_id}/video_step_detect")
    async def gt_video_step_detect(
        trial_id: str,
        body: Optional[VideoStepDetectRequest] = None,
    ) -> Dict[str, Any]:
        try:
            b = body or VideoStepDetectRequest()
            return store.run_video_step_detection(
                trial_id.upper(),
                video_start_s=b.video_start_s,
                video_end_s=b.video_end_s,
                roi_norm=b.roi_norm,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @router.post("/api/gt/trials/{trial_id}/save")
    async def gt_save_trial(trial_id: str, body: SaveAnnotationRequest) -> Dict[str, Any]:
        try:
            saved = store.save_trial_annotation(trial_id.upper(), body.model_dump())
            return {
                "saved": saved,
                "csv_path": str(store.annotations_csv_path),
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/api/gt/video/{trial_id}")
    async def gt_stream_video(trial_id: str, request: Request) -> Response:
        vp = store.get_video_path(trial_id.upper())
        if vp is None or not vp.exists():
            raise HTTPException(status_code=404, detail=f"Video not found for {trial_id}")
        return _build_range_video_response(request, vp)

    @router.get("/api/gt/frame/{trial_id}")
    async def gt_get_frame(
        trial_id: str,
        frame_idx: Optional[int] = Query(default=None, ge=0),
        t_s: Optional[float] = Query(default=None, ge=0.0),
        rotate_deg: int = Query(default=0),
        max_width: int = Query(default=960, ge=320, le=1920),
    ) -> Response:
        tid = trial_id.upper()
        vp = store.get_video_path(tid)
        vmeta = store.get_video_meta(tid)
        if vp is None or vmeta is None:
            raise HTTPException(status_code=404, detail=f"Video not found for {tid}")

        if frame_idx is not None:
            idx = max(0, min(int(frame_idx), max(0, vmeta.frame_count - 1)))
        elif t_s is not None:
            idx = vmeta.nearest_frame(t_s)
        else:
            idx = 0

        try:
            jpg = streamer.get_jpeg_frame(
                vp,
                frame_idx=idx,
                rotation_deg=vmeta.rotation_deg,
                manual_rotate_deg=rotate_deg,
                max_width=max_width,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        pts_s = vmeta.pts_at(idx)
        return Response(
            content=jpg,
            media_type="image/jpeg",
            headers={
                "Cache-Control": "no-store",
                "X-Frame-Idx": str(idx),
                "X-Pts-S": f"{pts_s:.6f}",
                "X-Frame-Count": str(vmeta.frame_count),
                "X-Duration-S": f"{vmeta.duration_s:.6f}",
            },
        )

    @router.get("/api/gt/pts/{trial_id}")
    async def gt_nearest_frame(
        trial_id: str,
        t_s: Optional[float] = Query(default=None, ge=0.0),
        frame_idx: Optional[int] = Query(default=None, ge=0),
    ) -> Dict[str, Any]:
        vmeta = store.get_video_meta(trial_id.upper())
        if vmeta is None:
            raise HTTPException(status_code=404, detail=f"Video not found for {trial_id}")
        if frame_idx is not None:
            idx = max(0, min(int(frame_idx), max(0, vmeta.frame_count - 1)))
        else:
            idx = vmeta.nearest_frame(float(t_s or 0.0))
        return {
            "frame_idx": idx,
            "pts_s": round(vmeta.pts_at(idx), 6),
            "frame_count": vmeta.frame_count,
            "duration_s": vmeta.duration_s,
            "pts_source": vmeta.pts_source,
        }

    @router.get("/gt/step_blind", response_class=HTMLResponse)
    async def gt_step_blind_index() -> HTMLResponse:
        if not STEP_BLIND_HTML.exists():
            raise HTTPException(status_code=500, detail="Step blind UI missing")
        return HTMLResponse(STEP_BLIND_HTML.read_text(encoding="utf-8"))

    def _load_step_blind_state() -> Dict[str, Any]:
        res_p = store.dataset_root / "annotations" / "clemson_step_results.json"
        if not res_p.exists():
            raise HTTPException(status_code=404, detail="clemson_step_results.json missing")
        clips_raw = json.loads(res_p.read_text(encoding="utf-8")).get("watch_clock_6x30s_verification_clips", [])
        gt_p = store.dataset_root / "annotations" / "step_6x30s_manual_gt.json"
        gt_saved: Dict[str, int] = json.loads(gt_p.read_text(encoding="utf-8")) if gt_p.exists() else {}
        blind_clips = []
        comp_rows = []
        for c in clips_raw:
            tid = c["trial"]
            m_gt = gt_saved.get(tid)
            blind_clips.append({
                "trial": tid,
                "participant": c["participant"],
                "speed_kmh": c["speed_kmh"],
                "imu_window_s": c["imu_window_s"],
                "video_window_s_est": c["video_window_s_est"],
                "clip_file": c.get("clip_file", ""),
                "manual_gt_steps_30s": m_gt,
            })
            if m_gt is not None:
                pred = int(c["dsp_pred_steps_30s"])
                signed_err = pred - int(m_gt)
                ape = 100.0 * abs(signed_err) / max(1, int(m_gt))
                comp_rows.append({
                    "trial": tid,
                    "participant": c["participant"],
                    "speed_kmh": c["speed_kmh"],
                    "manual_gt_steps_30s": int(m_gt),
                    "dsp_pred_steps_30s": pred,
                    "signed_err": signed_err,
                    "ape_pct": round(ape, 2),
                })
        comp = {
            "counted_n": len(comp_rows),
            "rows": comp_rows,
            "mae_steps": round(sum(abs(r["signed_err"]) for r in comp_rows) / max(1, len(comp_rows)), 2) if comp_rows else 0.0,
            "mape_pct": round(sum(r["ape_pct"] for r in comp_rows) / max(1, len(comp_rows)), 2) if comp_rows else 0.0,
        }
        return {"clips": blind_clips, "comparison": comp}

    @router.get("/api/gt/step_blind/clips")
    async def gt_step_blind_clips() -> Dict[str, Any]:
        return _load_step_blind_state()

    @router.post("/api/gt/step_blind/submit")
    async def gt_step_blind_submit(body: StepBlindSubmitRequest) -> Dict[str, Any]:
        tid = body.trial.upper()
        gt_p = store.dataset_root / "annotations" / "step_6x30s_manual_gt.json"
        gt_saved: Dict[str, int] = json.loads(gt_p.read_text(encoding="utf-8")) if gt_p.exists() else {}
        gt_saved[tid] = int(body.manual_gt_steps_30s)
        gt_p.write_text(json.dumps(gt_saved, indent=2), encoding="utf-8")
        return _load_step_blind_state()

    return router


def create_gt_app(dataset_root: Path) -> FastAPI:
    app = FastAPI(title="watch_clock Ground Truth Verifier (M08.2 / M08.3)")
    store = GroundTruthStore(dataset_root=dataset_root)
    streamer = InMemoryFrameStreamer()
    router = create_gt_router(store=store, frame_streamer=streamer)
    app.include_router(router)

    @app.get("/", response_class=HTMLResponse)
    async def root_redirect() -> HTMLResponse:
        return HTMLResponse('<meta http-equiv="refresh" content="0; url=/gt">')

    return app
