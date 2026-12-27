"""FastAPI + WebSocket local server for watch_clock Web Data Collector (M06 Stage 1)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hmac
import ipaddress
from pathlib import Path
import secrets
import socket
from typing import Any, Dict, List, Optional, Set

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from .android_sync import import_session_bundle_bytes
from .protocol import LabelId
from .quality_auditor import analyze_csv_file
from .session_manager import CollectorSessionManager, CollectorState, SessionConfig
from tools.ground_truth.store import GroundTruthStore
from tools.ground_truth.video_pts import InMemoryFrameStreamer
from tools.ground_truth.web_app import create_gt_router

STATIC_INDEX = Path(__file__).resolve().parent / "static" / "index.html"


class ConnectRequest(BaseModel):
    address: Optional[str] = None
    device_name: str = "watch_clock_bringup"


class StartSessionRequest(BaseModel):
    participant_id: str = Field(default="P01", min_length=1, max_length=32)
    trial_id: Optional[int] = Field(default=None, ge=1, le=999999)
    session_type: str = Field(default="PILOT", max_length=16)
    label_id: int = Field(default=int(LabelId.HEEL_STRIKE), ge=0, le=255)
    verified_label: str = Field(default="UNVERIFIED", max_length=32)
    video_verified: bool = False
    step_count_gt: Optional[int] = Field(default=None, ge=0, le=1000000)
    fall_event: bool = False
    fall_verified: bool = False
    speed_kmh: Optional[float] = Field(default=None, ge=0.0, le=60.0)
    environment: str = Field(default="Indoor Lab", max_length=64)
    wrist_side: str = Field(default="left_dorsal", max_length=32)
    duration_s: float = Field(default=60.0, ge=0.0, le=3600.0)
    countdown_s: int = Field(default=5, ge=0, le=30)
    notes: str = Field(default="", max_length=256)


class UpdateMetadataRequest(BaseModel):
    verified_label: Optional[str] = Field(default=None, max_length=32)
    video_verified: Optional[bool] = None
    step_count_gt: Optional[int] = Field(default=None, ge=0, le=1000000)
    clear_step_count_gt: bool = False
    fall_event: Optional[bool] = None
    fall_verified: Optional[bool] = None
    notes: Optional[str] = Field(default=None, max_length=256)


class LoginRequest(BaseModel):
    pin: str = Field(min_length=4, max_length=32)


def get_lan_ipv4_addresses() -> List[str]:
    ips: List[str] = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, family=socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    if not ips:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("192.0.2.1", 80))
                ip = s.getsockname()[0]
                if not ip.startswith("127."):
                    ips.append(ip)
        except OSError:
            pass
    return ips


def _unwrap_ip(host: Optional[str]) -> Optional[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    if not host:
        return None
    try:
        ip = ipaddress.ip_address(host)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        return ip
    except ValueError:
        return None


def is_trusted_client_host(host: Optional[str]) -> bool:
    if host == "testclient":
        return True
    ip = _unwrap_ip(host)
    if ip is None:
        return False
    return bool(ip.is_loopback or ip.is_private or ip.is_link_local)


def is_loopback_host(host: Optional[str]) -> bool:
    if host == "testclient":
        return True
    ip = _unwrap_ip(host)
    return bool(ip is not None and ip.is_loopback)


def create_app(
    manager: CollectorSessionManager,
    pin: Optional[str] = None,
    require_local_auth: bool = False,
) -> FastAPI:
    auth_pin = pin or f"{secrets.randbelow(900000) + 100000}"
    valid_tokens: Set[str] = set()
    ws_clients: Set[WebSocket] = set()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        loop = asyncio.get_running_loop()
        manager.attach_loop(loop)

        async def _broadcaster() -> None:
            while True:
                await asyncio.sleep(0.1)  # 10 Hz throttled UI update
                snap = manager.get_snapshot(pop_chart=True)
                if not ws_clients:
                    continue
                dead: List[WebSocket] = []
                for ws in list(ws_clients):
                    try:
                        await ws.send_json(snap)
                    except Exception:
                        dead.append(ws)
                for ws in dead:
                    ws_clients.discard(ws)

        task = asyncio.create_task(_broadcaster())
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            if getattr(app.state, "gt_frame_streamer", None) is not None:
                app.state.gt_frame_streamer.close_all()
            if manager.state in (CollectorState.COUNTDOWN, CollectorState.RECORDING):
                try:
                    await manager.shutdown_cleanup()
                except Exception:
                    pass
            else:
                await manager.ble_client.disconnect()

    app = FastAPI(title="watch_clock Local Web Collector", lifespan=lifespan)
    app.state.auth_pin = auth_pin

    @app.middleware("http")
    async def trusted_lan_guard(request: Request, call_next):
        host = request.client.host if request.client else None
        if not is_trusted_client_host(host):
            return HTMLResponse("Forbidden: untrusted client network", status_code=403)
        return await call_next(request)

    def _check_auth(host: Optional[str], token: Optional[str]) -> bool:
        if not require_local_auth and is_loopback_host(host):
            return True
        if not token:
            return False
        return any(hmac.compare_digest(token, valid) for valid in valid_tokens)

    def require_auth(
        request: Request,
        x_collector_token: Optional[str] = Header(default=None),
        token: Optional[str] = Query(default=None),
    ) -> None:
        host = request.client.host if request.client else None
        supplied = x_collector_token or token
        if not _check_auth(host, supplied):
            raise HTTPException(status_code=401, detail="Authentication PIN required")

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        if not STATIC_INDEX.exists():
            raise HTTPException(status_code=500, detail="UI asset missing")
        return HTMLResponse(STATIC_INDEX.read_text(encoding="utf-8"))

    @app.get("/api/auth/status")
    async def auth_status(
        request: Request,
        x_collector_token: Optional[str] = Header(default=None),
        token: Optional[str] = Query(default=None),
    ) -> Dict[str, Any]:
        host = request.client.host if request.client else None
        local = is_loopback_host(host)
        supplied = x_collector_token or token
        authorized = _check_auth(host, supplied)
        return {
            "is_local": local,
            "auth_required": bool(require_local_auth or not local),
            "authorized": authorized,
        }

    @app.post("/api/auth/login")
    async def auth_login(body: LoginRequest) -> Dict[str, Any]:
        if not hmac.compare_digest(body.pin.strip(), auth_pin):
            raise HTTPException(status_code=401, detail="Incorrect PIN")
        new_token = secrets.token_urlsafe(24)
        valid_tokens.add(new_token)
        return {"authorized": True, "token": new_token}

    @app.get("/api/state", dependencies=[Depends(require_auth)])
    async def get_state() -> Dict[str, Any]:
        return manager.get_snapshot(pop_chart=False)

    @app.post("/api/ble/scan", dependencies=[Depends(require_auth)])
    async def ble_scan(timeout_s: float = Query(default=4.0, ge=1.0, le=15.0)) -> Dict[str, Any]:
        try:
            devices = await manager.scan(timeout_s=timeout_s)
            return {"devices": devices}
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/ble/connect", dependencies=[Depends(require_auth)])
    async def ble_connect(body: ConnectRequest) -> Dict[str, Any]:
        try:
            return await manager.connect(address=body.address, device_name=body.device_name)
        except RuntimeError as exc:
            code = 409 if manager.state != CollectorState.IDLE else 400
            raise HTTPException(status_code=code, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/ble/disconnect", dependencies=[Depends(require_auth)])
    async def ble_disconnect() -> Dict[str, Any]:
        return await manager.disconnect()

    @app.post("/api/session/start", dependencies=[Depends(require_auth)])
    async def session_start(body: StartSessionRequest) -> Dict[str, Any]:
        try:
            cfg = SessionConfig(
                participant_id=body.participant_id,
                trial_id=body.trial_id,
                session_type=body.session_type,
                label_id=body.label_id,
                verified_label=body.verified_label,
                video_verified=body.video_verified,
                step_count_gt=body.step_count_gt,
                fall_event=body.fall_event,
                fall_verified=body.fall_verified,
                speed_kmh=body.speed_kmh,
                environment=body.environment,
                wrist_side=body.wrist_side,
                duration_s=body.duration_s,
                countdown_s=body.countdown_s,
                notes=body.notes,
            )
            return await manager.start_session(cfg)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/session/stop", dependencies=[Depends(require_auth)])
    async def session_stop() -> Dict[str, Any]:
        try:
            return await manager.stop_session()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/session/mark", dependencies=[Depends(require_auth)])
    async def session_mark() -> Dict[str, Any]:
        try:
            return await manager.mark_event()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/sessions", dependencies=[Depends(require_auth)])
    async def sessions_list() -> Dict[str, Any]:
        return {"sessions": manager.list_sessions()}

    @app.post("/api/sessions/import_bundle", dependencies=[Depends(require_auth)])
    async def session_import_bundle(request: Request) -> Dict[str, Any]:
        body = await request.body()
        if not body:
            raise HTTPException(status_code=400, detail="Empty bundle body")
        if len(body) > 32 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Bundle exceeds 32 MB limit")
        try:
            result = import_session_bundle_bytes(manager.data_dir, body)
            return result
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/sessions/{stem}/csv", dependencies=[Depends(require_auth)])
    async def session_download_csv(stem: str) -> FileResponse:
        try:
            path = manager.resolve_session_file(stem, ".csv")
            return FileResponse(
                path=path,
                media_type="text/csv",
                filename=f"{stem}.csv",
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/sessions/{stem}/meta", dependencies=[Depends(require_auth)])
    async def session_download_meta(stem: str) -> FileResponse:
        try:
            path = manager.resolve_session_file(stem, "_meta.json")
            return FileResponse(
                path=path,
                media_type="application/json",
                filename=f"{stem}_meta.json",
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.patch("/api/sessions/{stem}/metadata", dependencies=[Depends(require_auth)])
    async def session_update_metadata(stem: str, body: UpdateMetadataRequest) -> Dict[str, Any]:
        try:
            updated = manager.update_session_metadata(
                stem=stem,
                verified_label=body.verified_label,
                video_verified=body.video_verified,
                step_count_gt=body.step_count_gt,
                clear_step_count_gt=body.clear_step_count_gt,
                fall_event=body.fall_event,
                fall_verified=body.fall_verified,
                notes=body.notes,
            )
            return {"session": updated}
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/sessions/{stem}/audit", dependencies=[Depends(require_auth)])
    async def session_audit(stem: str) -> Dict[str, Any]:
        try:
            csv_path = manager.resolve_session_file(stem, ".csv")
            meta_path = manager.resolve_session_file(stem, "_meta.json")
            return analyze_csv_file(csv_path, meta_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.websocket("/ws")
    async def websocket_telemetry(
        websocket: WebSocket,
        token: Optional[str] = Query(default=None),
    ) -> None:
        host = websocket.client.host if websocket.client else None
        if not is_trusted_client_host(host) or not _check_auth(host, token):
            await websocket.close(code=4401)
            return
        await websocket.accept()
        ws_clients.add(websocket)
        try:
            await websocket.send_json(manager.get_snapshot(pop_chart=False))
            while True:
                # Keep socket open; client does not need to spam upstream frames.
                await websocket.receive_text()
        except WebSocketDisconnect:
            ws_clients.discard(websocket)
        except Exception:
            ws_clients.discard(websocket)

    dataset_root = manager.data_dir.parent if manager.data_dir.name == "collected" else manager.data_dir
    gt_store = GroundTruthStore(dataset_root=dataset_root)
    gt_streamer = InMemoryFrameStreamer()
    app.state.gt_frame_streamer = gt_streamer
    app.include_router(
        create_gt_router(store=gt_store, frame_streamer=gt_streamer),
        dependencies=[Depends(require_auth)],
    )

    return app
