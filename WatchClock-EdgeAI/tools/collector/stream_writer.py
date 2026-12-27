"""Crash-resilient CSV + raw binary stream writer reusable for M04.2 and M06."""

from __future__ import annotations

import csv
import json
from dataclasses import asdict
from pathlib import Path
import time
from typing import Optional

from .protocol import ImuBatchPacket, SessionMetaPacket, StopSummaryPacket

CSV_HEADER = [
    "sample_index",
    "timestamp_us",
    "timestamp_valid",
    "ax",
    "ay",
    "az",
    "gx",
    "gy",
    "gz",
    "session_id",
    "seq_num",
    "label_id",
    "flags",
    "gps_speed_cms",
    "dropped_batches",
]


class SessionStreamWriter:
    """Appends raw 148 B wire packets to .bin and decoded samples to .csv with periodic flush."""

    def __init__(
        self,
        out_dir: Path,
        stem: str,
        odr_hz: int = 200,
        flush_interval_s: float = 1.0,
    ) -> None:
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.stem = stem
        self.odr_hz = max(1, int(odr_hz))
        self.sample_period_us = round(1_000_000 / self.odr_hz)
        self.flush_interval_s = flush_interval_s

        self.bin_path = self.out_dir / f"{stem}.bin"
        self.csv_path = self.out_dir / f"{stem}.csv"
        self.meta_path = self.out_dir / f"{stem}_meta.json"
        self.report_path = self.out_dir / f"{stem}_quality_report.json"

        self._bin_fp = self.bin_path.open("wb")
        self._csv_fp = self.csv_path.open("w", newline="", encoding="utf-8")
        self._csv_writer = csv.writer(self._csv_fp)
        self._csv_writer.writerow(CSV_HEADER)
        self._csv_fp.flush()

        self._last_flush = time.monotonic()
        self.batches_written = 0
        self.samples_written = 0

    def set_odr_hz(self, odr_hz: int) -> None:
        if odr_hz > 0:
            self.odr_hz = int(odr_hz)
            self.sample_period_us = round(1_000_000 / self.odr_hz)

    def write_packet(self, raw_bytes: bytes, pkt: ImuBatchPacket) -> None:
        self._bin_fp.write(raw_bytes)
        ts_valid_int = 1 if pkt.timestamp_valid else 0
        for idx, (ax, ay, az, gx, gy, gz) in enumerate(pkt.samples):
            sample_index = pkt.first_sample_index + idx
            timestamp_us = (
                pkt.t0_us + idx * self.sample_period_us if pkt.timestamp_valid else 0
            )
            self._csv_writer.writerow(
                [
                    sample_index,
                    timestamp_us,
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
        self.batches_written += 1
        self.samples_written += pkt.sample_count

        now = time.monotonic()
        if (now - self._last_flush) >= self.flush_interval_s:
            self.flush()
            self._last_flush = now

    def flush(self) -> None:
        self._bin_fp.flush()
        self._csv_fp.flush()

    def write_metadata(
        self,
        session_meta: Optional[SessionMetaPacket],
        stop_summary: Optional[StopSummaryPacket],
        extra: Optional[dict] = None,
    ) -> None:
        payload = {
            "session_meta": asdict(session_meta) if session_meta is not None else None,
            "stop_summary": asdict(stop_summary) if stop_summary is not None else None,
            "files": {
                "bin": self.bin_path.name,
                "csv": self.csv_path.name,
            },
        }
        if extra:
            payload.update(extra)
        self.meta_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def write_quality_report(self, report: dict) -> None:
        self.report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    def close(self) -> None:
        try:
            self.flush()
        finally:
            self._bin_fp.close()
            self._csv_fp.close()
