"""True PTS reader (PyAV / ffprobe / ISOBMFF stts+ctts) and in-memory frame streamer."""

from __future__ import annotations

import bisect
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
import importlib.util
import json
from pathlib import Path
import shutil
import struct
import subprocess
import threading
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np


@dataclass
class VideoMetadata:
    video_path: str
    frame_pts_s: np.ndarray  # float64, shape (N,)
    duration_s: float
    fps_mean: float
    fps_min: float
    fps_max: float
    vfr: bool
    width: int
    height: int
    rotation_deg: int
    video_start_local: str
    pts_source: str

    @property
    def frame_count(self) -> int:
        return int(len(self.frame_pts_s))

    def pts_at(self, frame_idx: int) -> float:
        if len(self.frame_pts_s) == 0:
            return 0.0
        idx = max(0, min(int(frame_idx), len(self.frame_pts_s) - 1))
        return float(self.frame_pts_s[idx])

    def nearest_frame(self, time_s: float) -> int:
        if len(self.frame_pts_s) == 0:
            return 0
        pos = int(bisect.bisect_left(self.frame_pts_s, float(time_s)))
        if pos <= 0:
            return 0
        if pos >= len(self.frame_pts_s):
            return len(self.frame_pts_s) - 1
        before = abs(float(self.frame_pts_s[pos - 1]) - float(time_s))
        after = abs(float(self.frame_pts_s[pos]) - float(time_s))
        return (pos - 1) if before <= after else pos


def _iter_atoms(f, start: int, end: int):
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        hdr = f.read(8)
        if len(hdr) < 8:
            break
        size, typ = struct.unpack(">I4s", hdr)
        hdr_size = 8
        if size == 1:
            ext = f.read(8)
            if len(ext) < 8:
                break
            size = struct.unpack(">Q", ext)[0]
            hdr_size = 16
        elif size == 0:
            size = end - pos
        if size < hdr_size:
            break
        atom_end = min(pos + size, end)
        yield typ.decode("latin1"), pos + hdr_size, atom_end
        pos = atom_end


def _rotation_from_tkhd_matrix(matrix_vals: Tuple[int, ...]) -> int:
    # 3x3 fixed-point matrix: [a, b, u, c, d, v, x, y, w], a/b/c/d in 16.16 fixed point
    a = matrix_vals[0] / 65536.0
    b = matrix_vals[1] / 65536.0
    c = matrix_vals[3] / 65536.0
    d = matrix_vals[4] / 65536.0
    if abs(a) < 0.2 and abs(d) < 0.2:
        if b > 0.5 and c < -0.5:
            return 90
        if b < -0.5 and c > 0.5:
            return 270
    if a < -0.5 and d < -0.5:
        return 180
    return 0


def _parse_isobmff(path: Path) -> Dict[str, object]:
    file_size = path.stat().st_size
    info: Dict[str, object] = {
        "video_start_local": "",
        "duration_s": 0.0,
        "width": 0,
        "height": 0,
        "rotation_deg": 0,
        "timescale": 600,
        "stts_entries": [],
        "ctts_entries": [],
    }
    with path.open("rb") as f:
        moov_range: Optional[Tuple[int, int]] = None
        for typ, cs, ce in _iter_atoms(f, 0, file_size):
            if typ == "moov":
                moov_range = (cs, ce)
                break
        if moov_range is None:
            raise ValueError(f"Missing moov atom in {path}")

        for typ, cs, ce in _iter_atoms(f, moov_range[0], moov_range[1]):
            if typ == "mvhd":
                f.seek(cs)
                ver = f.read(1)[0]
                f.read(3)
                if ver == 1:
                    _, _, timescale, duration = struct.unpack(">QQIQ", f.read(28))
                else:
                    _, _, timescale, duration = struct.unpack(">IIII", f.read(16))
                if timescale > 0:
                    info["duration_s"] = duration / float(timescale)
            elif typ == "meta":
                # QuickTime meta may have fullbox header (4 bytes) or direct children
                for mtyp, mcs, mce in _iter_atoms(f, cs, ce):
                    if mtyp in ("keys", "ilst"):
                        pass
                # Parse com.apple.quicktime.creationdate substring cleanly if present
                f.seek(cs)
                raw_meta = f.read(min(ce - cs, 1024 * 256))
                marker = b"com.apple.quicktime.creationdate"
                idx = raw_meta.find(marker)
                if idx != -1:
                    tail = raw_meta[idx:idx + 512].decode("latin1", errors="ignore")
                    import re

                    m = re.search(r"(20\d{2}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:?\d{2})", tail)
                    if m:
                        dt_s = m.group(1)
                        try:
                            dt = datetime.fromisoformat(dt_s)
                            info["video_start_local"] = dt.isoformat()
                        except ValueError:
                            info["video_start_local"] = dt_s
            elif typ == "udta":
                f.seek(cs)
                raw_udta = f.read(min(ce - cs, 1024 * 256))
                import re

                m = re.search(
                    r"(20\d{2}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[+-]\d{2}:?\d{2}|Z))",
                    raw_udta.decode("latin1", errors="ignore"),
                )
                if m and not info["video_start_local"]:
                    info["video_start_local"] = m.group(1)
            elif typ == "trak":
                # Check whether this track is video via mdia/hdlr
                is_video = False
                tkhd_info: Optional[Tuple[int, int, int]] = None
                mdhd_ts = 0
                stts_entries: List[Tuple[int, int]] = []
                ctts_entries: List[Tuple[int, int]] = []

                for ttyp, tcs, tce in _iter_atoms(f, cs, ce):
                    if ttyp == "tkhd":
                        f.seek(tcs)
                        ver = f.read(1)[0]
                        f.read(3)
                        if ver == 1:
                            f.read(8 + 8 + 4 + 4 + 8)
                        else:
                            f.read(4 + 4 + 4 + 4 + 4)
                        f.read(8 + 2 + 2 + 2 + 2)
                        mat = struct.unpack(">9i", f.read(36))
                        w_fp, h_fp = struct.unpack(">II", f.read(8))
                        tkhd_info = (int(round(w_fp / 65536.0)), int(round(h_fp / 65536.0)), _rotation_from_tkhd_matrix(mat))
                    elif ttyp == "mdia":
                        for mtyp, mcs, mce in _iter_atoms(f, tcs, tce):
                            if mtyp == "mdhd":
                                f.seek(mcs)
                                ver = f.read(1)[0]
                                f.read(3)
                                if ver == 1:
                                    _, _, mts, _ = struct.unpack(">QQIQ", f.read(28))
                                else:
                                    _, _, mts, _ = struct.unpack(">IIII", f.read(16))
                                mdhd_ts = int(mts)
                            elif mtyp == "hdlr":
                                f.seek(mcs + 8)
                                handler = f.read(4)
                                if handler == b"vide":
                                    is_video = True
                            elif mtyp == "minf":
                                for ntyp, ncs, nce in _iter_atoms(f, mcs, mce):
                                    if ntyp == "stbl":
                                        for styp, scs, sce in _iter_atoms(f, ncs, nce):
                                            if styp == "stts":
                                                f.seek(scs + 4)
                                                count = struct.unpack(">I", f.read(4))[0]
                                                buf = f.read(count * 8)
                                                stts_entries = [
                                                    struct.unpack(">II", buf[i * 8:(i + 1) * 8])
                                                    for i in range(count)
                                                ]
                                            elif styp == "ctts":
                                                f.seek(scs)
                                                ver = f.read(1)[0]
                                                f.read(3)
                                                count = struct.unpack(">I", f.read(4))[0]
                                                buf = f.read(count * 8)
                                                # Apple QuickTime .MOV uses signed int32 composition offsets even in ver=0
                                                fmt = ">Ii"
                                                ctts_entries = [
                                                    struct.unpack(fmt, buf[i * 8:(i + 1) * 8])
                                                    for i in range(count)
                                                ]

                if is_video and stts_entries:
                    if tkhd_info is not None:
                        w_raw, h_raw, rot = tkhd_info
                        if rot in (90, 270):
                            info["width"] = h_raw
                            info["height"] = w_raw
                        else:
                            info["width"] = w_raw
                            info["height"] = h_raw
                        info["rotation_deg"] = rot
                    info["timescale"] = mdhd_ts or 600
                    info["stts_entries"] = stts_entries
                    info["ctts_entries"] = ctts_entries
    return info


def _pts_from_pyav(path: Path) -> Optional[np.ndarray]:
    if importlib.util.find_spec("av") is None:
        return None
    import av  # type: ignore

    pts_list: List[float] = []
    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        tb = float(stream.time_base)
        for packet in container.demux(stream):
            if packet.pts is not None:
                pts_list.append(float(packet.pts) * tb)
    if not pts_list:
        return None
    pts = np.asarray(sorted(pts_list), dtype=np.float64)
    pts -= pts[0]
    return pts


def _pts_from_ffprobe(path: Path) -> Optional[np.ndarray]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "packet=pts_time",
        "-of",
        "json",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    if res.returncode != 0:
        return None
    data = json.loads(res.stdout or "{}")
    pts_list = [float(p["pts_time"]) for p in data.get("packets", []) if p.get("pts_time") is not None]
    if not pts_list:
        return None
    pts = np.asarray(sorted(pts_list), dtype=np.float64)
    pts -= pts[0]
    return pts


def _pts_from_isobmff(stts_entries: List[Tuple[int, int]], ctts_entries: List[Tuple[int, int]], timescale: int) -> np.ndarray:
    dts_ticks: List[int] = []
    t = 0
    for sample_count, sample_delta in stts_entries:
        for _ in range(sample_count):
            dts_ticks.append(t)
            t += sample_delta

    if ctts_entries:
        cto_ticks: List[int] = []
        for sample_count, offset in ctts_entries:
            cto_ticks.extend([offset] * sample_count)
        n = min(len(dts_ticks), len(cto_ticks))
        pts_ticks = [dts_ticks[i] + cto_ticks[i] for i in range(n)]
        if len(dts_ticks) > n:
            pts_ticks.extend(dts_ticks[n:])
        pts = np.asarray(sorted(pts_ticks), dtype=np.float64) / float(timescale)
    else:
        pts = np.asarray(dts_ticks, dtype=np.float64) / float(timescale)

    if len(pts) > 0:
        pts -= pts[0]
    return pts


def read_video_metadata(video_path: Path) -> VideoMetadata:
    """Read true VFR PTS timestamps and orientation without assuming fixed 60 FPS."""
    path = Path(video_path)
    meta = _parse_isobmff(path)
    timescale = int(meta["timescale"])  # type: ignore[arg-type]
    stts_entries: List[Tuple[int, int]] = meta["stts_entries"]  # type: ignore[assignment]
    ctts_entries: List[Tuple[int, int]] = meta["ctts_entries"]  # type: ignore[assignment]

    pts = _pts_from_pyav(path)
    pts_source = "pyav"
    if pts is None:
        pts = _pts_from_ffprobe(path)
        pts_source = "ffprobe"
    if pts is None:
        pts = _pts_from_isobmff(stts_entries, ctts_entries, timescale)
        pts_source = "isobmff_stts_ctts" if ctts_entries else "isobmff_stts"

    deltas = np.diff(pts) if len(pts) > 1 else np.asarray([1.0 / 60.0], dtype=np.float64)
    pos_deltas = deltas[deltas > 1e-6]
    if len(pos_deltas) == 0:
        pos_deltas = np.asarray([1.0 / 60.0], dtype=np.float64)
    fps_vals = 1.0 / pos_deltas
    fps_min = float(np.min(fps_vals))
    fps_max = float(np.max(fps_vals))
    duration_s = float(meta["duration_s"]) or (float(pts[-1]) + float(pos_deltas[-1]) if len(pts) > 0 else 0.0)
    fps_mean = (len(pts) / duration_s) if duration_s > 0 else float(np.mean(fps_vals))

    return VideoMetadata(
        video_path=str(path),
        frame_pts_s=pts,
        duration_s=round(duration_s, 6),
        fps_mean=round(fps_mean, 4),
        fps_min=round(fps_min, 3),
        fps_max=round(fps_max, 3),
        vfr=bool((fps_max - fps_min) > 0.5),
        width=int(meta["width"]),  # type: ignore[arg-type]
        height=int(meta["height"]),  # type: ignore[arg-type]
        rotation_deg=int(meta["rotation_deg"]),  # type: ignore[arg-type]
        video_start_local=str(meta["video_start_local"]),
        pts_source=pts_source,
    )


class InMemoryFrameStreamer:
    """Thread-safe OpenCV reader + bounded RAM JPEG cache (never writes frames to disk)."""

    def __init__(self, max_open_caps: int = 3, max_cached_frames: int = 36) -> None:
        self._lock = threading.Lock()
        self._caps: "OrderedDict[str, Tuple[cv2.VideoCapture, int]]" = OrderedDict()
        self._frames: "OrderedDict[Tuple[str, int, int, int], bytes]" = OrderedDict()
        self._max_open_caps = max_open_caps
        self._max_cached_frames = max_cached_frames

    def _get_cap(self, key: str) -> Tuple[cv2.VideoCapture, int]:
        if key in self._caps:
            self._caps.move_to_end(key)
            return self._caps[key]
        cap = cv2.VideoCapture(key)
        if not cap.isOpened():
            raise RuntimeError(f"Cannot open video file: {key}")
        # Force OpenCV auto-orientation when supported so T065 rot=90 renders upright
        cap.set(cv2.CAP_PROP_ORIENTATION_AUTO, 1.0)
        while len(self._caps) >= self._max_open_caps:
            _, (old_cap, _) = self._caps.popitem(last=False)
            old_cap.release()
        self._caps[key] = (cap, -1)
        return self._caps[key]

    def get_jpeg_frame(
        self,
        video_path: Path,
        frame_idx: int,
        rotation_deg: int = 0,
        manual_rotate_deg: int = 0,
        max_width: int = 960,
        jpeg_quality: int = 82,
    ) -> bytes:
        key = str(Path(video_path).resolve())
        cache_key = (key, int(frame_idx), int(manual_rotate_deg) % 360, int(max_width))
        with self._lock:
            if cache_key in self._frames:
                self._frames.move_to_end(cache_key)
                return self._frames[cache_key]

            cap, cur_idx = self._get_cap(key)
            target = max(0, int(frame_idx))
            # Sequential step forward when close (fast ~15-20ms vs 700ms keyframe seek)
            if cur_idx >= 0 and 0 < (target - cur_idx) <= 18:
                ok = True
                frame = None
                for _ in range(target - cur_idx):
                    ok, frame = cap.read()
                    if not ok:
                        break
            else:
                cap.set(cv2.CAP_PROP_POS_FRAMES, float(target))
                ok, frame = cap.read()

            if not ok or frame is None:
                # Re-open once in case capture handle reached EOF
                cap.release()
                self._caps.pop(key, None)
                cap, _ = self._get_cap(key)
                cap.set(cv2.CAP_PROP_POS_FRAMES, float(target))
                ok, frame = cap.read()
                if not ok or frame is None:
                    raise RuntimeError(f"Failed decoding frame {target} from {video_path}")

            self._caps[key] = (cap, target)

            # Verify orientation: if container has rotation_deg in {90,270} and cap returned landscape, rotate manually
            h, w = frame.shape[:2]
            if rotation_deg in (90, 270) and w > h:
                if rotation_deg == 90:
                    frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
                else:
                    frame = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)

            rot_extra = int(manual_rotate_deg) % 360
            if rot_extra == 90:
                frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
            elif rot_extra == 180:
                frame = cv2.rotate(frame, cv2.ROTATE_180)
            elif rot_extra == 270:
                frame = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)

            fh, fw = frame.shape[:2]
            if max_width > 0 and max(fw, fh) > max_width:
                scale = max_width / float(max(fw, fh))
                frame = cv2.resize(
                    frame,
                    (max(2, int(round(fw * scale))), max(2, int(round(fh * scale)))),
                    interpolation=cv2.INTER_AREA,
                )

            ok_enc, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(jpeg_quality)])
            if not ok_enc:
                raise RuntimeError("JPEG encoding failed")
            data = buf.tobytes()

            self._frames[cache_key] = data
            while len(self._frames) > self._max_cached_frames:
                self._frames.popitem(last=False)
            return data

    def close_all(self) -> None:
        with self._lock:
            for cap, _ in self._caps.values():
                cap.release()
            self._caps.clear()
            self._frames.clear()
