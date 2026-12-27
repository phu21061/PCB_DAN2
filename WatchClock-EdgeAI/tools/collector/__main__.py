"""CLI entry point for M04.2 BLE integration checks and M06 data collection."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import time
from typing import Optional

from .ble_client import WatchClockBleClient
from .protocol import LabelId, STATUS_UUID
from .quality_auditor import SessionQualityAuditor, analyze_csv_file
from .stream_writer import SessionStreamWriter


def _parse_label(text: str) -> int:
    try:
        return int(text, 0)
    except ValueError:
        return int(LabelId[text.upper()])


async def run_probe_and_reconnect_test(
    address: Optional[str], name: str, out_dir: Path
) -> None:
    client = WatchClockBleClient(device_name=name, address=address)
    gatt = await client.scan_and_connect()
    print(
        f"[GATT] addr={gatt.address} mtu={gatt.mtu_size} "
        f"stream={gatt.has_stream}(ccc={gatt.stream_has_ccc}) "
        f"ctrl={gatt.has_ctrl}(ccc={gatt.ctrl_has_ccc}) status={gatt.has_status}"
    )
    assert client.client is not None
    status_bytes = await client.client.read_gatt_char(STATUS_UUID)
    print(f"[STATUS] {bytes(status_bytes).decode('utf-8', errors='replace')}")

    # Phase 1: Session 101 for 3 seconds, then abrupt disconnect mid-stream!
    aud1 = SessionQualityAuditor(expected_session_id=101)
    await client.subscribe_stream_and_ctrl(lambda _raw, pkt: aud1.observe_packet(pkt))
    ack1, meta1 = await client.start_session(101, LabelId.UNLABELED_IDLE)
    print(
        f"[SID=101 START] ack_status={ack1.status} odr={meta1.odr_hz} "
        f"mcu_mtu={meta1.effective_mtu} ring_cap={meta1.ring_capacity_batches} "
        f"start_idx={meta1.start_sample_index}"
    )
    await asyncio.sleep(3.0)
    print(
        f"[SID=101 PRE-DISCONNECT] pkts={aud1.packets_received} "
        f"samples={aud1.samples_received} missing={aud1.missing_sample_count}"
    )
    await client.disconnect()
    await asyncio.sleep(1.5)

    # Phase 2: Reconnect into SAME active session 101 (verify ring drain resumes cleanly, no stuck TX)
    gatt_r = await client.scan_and_connect()
    print(f"[RECONNECT-SAME] addr={gatt_r.address} mtu={gatt_r.mtu_size}")
    await client.subscribe_stream_and_ctrl(lambda _raw, pkt: aud1.observe_packet(pkt))
    await asyncio.sleep(2.5)
    stop1_ack, sum1 = await client.stop_session(101)
    first_miss_range = None
    if aud1._seen_sample_indices:
        smin = min(aud1._seen_sample_indices)
        smax = max(aud1._seen_sample_indices)
        missing_list = [i for i in range(smin, smax + 1) if i not in aud1._seen_sample_indices]
        if missing_list:
            first_miss_range = (missing_list[0], missing_list[-1], len(missing_list))
    print(
        f"[SID=101 STOP AFTER RECONNECT] stop_ack={stop1_ack.status} "
        f"mcu_gen={sum1.total_samples_generated} pc_unique={len(aud1._seen_sample_indices)} "
        f"missing={aud1.missing_sample_count} miss_range={first_miss_range} dup={aud1.duplicate_sample_count} "
        f"mcu_dropped_batches={sum1.total_dropped_batches}"
    )

    # Phase 3: Immediately start Session 102 on same connection (verify session isolation)
    aud2 = SessionQualityAuditor(expected_session_id=102)
    client.set_batch_callback(lambda _raw, pkt: aud2.observe_packet(pkt))
    ack2, meta2 = await client.start_session(102, LabelId.SYNC_GESTURE)
    print(
        f"[SID=102 START] ack_status={ack2.status} mcu_mtu={meta2.effective_mtu} "
        f"start_idx={meta2.start_sample_index}"
    )
    t0 = time.monotonic()
    await asyncio.sleep(4.0)
    stop_ack, summary = await client.stop_session(102)
    elapsed = time.monotonic() - t0
    rep = aud2.build_report(
        wall_elapsed_s=elapsed,
        mtu_size=gatt_r.mtu_size,
        direct_packets=client.reassembler.direct_packets,
        fragmented_packets=client.reassembler.fragmented_packets,
        reassembly_errors=client.reassembler.reassembly_errors,
        session_meta=meta2,
        stop_summary=summary,
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "probe_reconnect_report.json").write_text(
        json.dumps(rep, indent=2), encoding="utf-8"
    )
    print(
        f"[SID=102 STOP] stop_ack={stop_ack.status} wrong_sid={aud2.wrong_session_packets} "
        f"mcu_gen={summary.total_samples_generated} pc_unique={len(aud2._seen_sample_indices)} "
        f"missing={aud2.missing_sample_count} dup={aud2.duplicate_sample_count} "
        f"ooo={aud2.out_of_order_sample_count} tail_pkts={aud2.tail_packets} "
        f"frag_pkts={client.reassembler.fragmented_packets} direct_pkts={client.reassembler.direct_packets}"
    )
    await client.disconnect()


async def run_record(
    address: Optional[str],
    name: str,
    session_id: int,
    label_id: int,
    duration_s: float,
    out_dir: Path,
    stem: str,
) -> None:
    client = WatchClockBleClient(device_name=name, address=address)
    gatt = await client.scan_and_connect()
    print(f"[CONNECT] addr={gatt.address} pc_mtu={gatt.mtu_size}")

    writer = SessionStreamWriter(out_dir=out_dir, stem=stem)
    auditor = SessionQualityAuditor(expected_session_id=session_id)

    def on_batch(raw: bytes, pkt) -> None:
        auditor.observe_packet(pkt)
        writer.write_packet(raw, pkt)

    await client.subscribe_stream_and_ctrl(on_batch)
    ack, meta = await client.start_session(session_id, label_id)
    auditor.apply_session_meta(meta)
    writer.set_odr_hz(meta.odr_hz)
    print(
        f"[REC START] sid={session_id} label={label_id} ack={ack.status} "
        f"odr={meta.odr_hz}Hz acc=+/-{meta.accel_range_g}g({meta.accel_lsb_per_g} LSB/g) "
        f"gyr=+/-{meta.gyro_range_dps}dps mcu_mtu={meta.effective_mtu} ring_cap={meta.ring_capacity_batches}"
    )

    t0 = time.monotonic()
    last_print = t0
    while True:
        elapsed = time.monotonic() - t0
        if elapsed >= duration_s:
            break
        await asyncio.sleep(min(0.5, duration_s - elapsed))
        now = time.monotonic()
        if (now - last_print) >= 5.0:
            last_print = now
            print(
                f"  t={now - t0:5.1f}s pkts={auditor.packets_received} "
                f"samples={auditor.samples_received} miss={auditor.missing_sample_count} "
                f"ts_inv={auditor.timestamp_invalid_samples}"
            )

    stop_ack, summary = await client.stop_session(session_id)
    total_elapsed = time.monotonic() - t0
    writer.flush()
    report = auditor.build_report(
        wall_elapsed_s=total_elapsed,
        mtu_size=gatt.mtu_size,
        direct_packets=client.reassembler.direct_packets,
        fragmented_packets=client.reassembler.fragmented_packets,
        reassembly_errors=client.reassembler.reassembly_errors,
        session_meta=meta,
        stop_summary=summary,
    )
    writer.write_metadata(meta, summary, {"stop_ack_status": stop_ack.status})
    writer.write_quality_report(report)
    writer.close()
    await client.disconnect()
    print("[REC STOP SUMMARY]")
    print(json.dumps(report, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="watch_clock BLE Collector (M04.2 / M06)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_probe = sub.add_parser("probe", help="Verify GATT/CTRL/STREAM/MTU and disconnect/reconnect isolation")
    p_probe.add_argument("--address", default=None)
    p_probe.add_argument("--name", default="watch_clock_bringup")
    p_probe.add_argument("--out-dir", type=Path, default=Path("tools/collector/test_runs"))

    p_rec = sub.add_parser("record", help="Record a timed session into .bin, .csv, .json")
    p_rec.add_argument("--address", default=None)
    p_rec.add_argument("--name", default="watch_clock_bringup")
    p_rec.add_argument("--session-id", type=int, required=True)
    p_rec.add_argument("--label", default="UNLABELED_IDLE")
    p_rec.add_argument("--duration", type=float, default=60.0)
    p_rec.add_argument("--out-dir", type=Path, default=Path("tools/collector/test_runs"))
    p_rec.add_argument("--stem", required=True)

    p_web = sub.add_parser("web", help="Launch local FastAPI + WebSocket Web Data Collector")
    p_web.add_argument("--host", default="0.0.0.0")
    p_web.add_argument("--port", type=int, default=8000)
    p_web.add_argument("--data-dir", type=Path, default=Path("dataset/collected"))
    p_web.add_argument("--pin", default=None, help="Optional fixed 6-digit PIN for LAN access")

    p_audit = sub.add_parser("audit", help="Audit recorded CSV session(s) for distribution and integrity")
    p_audit.add_argument("target", type=Path, help="Path to CSV file or folder containing session CSVs")

    p_sync = sub.add_parser("sync-android", help="Pull and import Android Collector sessions via ADB")
    p_sync.add_argument("--data-dir", type=Path, default=Path("dataset/collected"))
    p_sync.add_argument("--adb", default=None, help="Optional path to adb binary")
    p_sync.add_argument("--serial", default=None, help="Optional ADB device serial")

    p_zip = sub.add_parser("import-zip", help="Import an Android exported *_bundle.zip into dataset_root")
    p_zip.add_argument("bundle", type=Path, help="Path to exported session bundle ZIP")
    p_zip.add_argument("--data-dir", type=Path, default=Path("dataset/collected"))

    args = parser.parse_args()
    if args.cmd == "probe":
        asyncio.run(run_probe_and_reconnect_test(args.address, args.name, args.out_dir))
    elif args.cmd == "record":
        asyncio.run(
            run_record(
                args.address,
                args.name,
                args.session_id,
                _parse_label(args.label),
                args.duration,
                args.out_dir,
                args.stem,
            )
        )
    elif args.cmd == "web":
        import uvicorn
        from .session_manager import CollectorSessionManager
        from .web_server import create_app, get_lan_ipv4_addresses

        manager = CollectorSessionManager(data_dir=args.data_dir)
        app = create_app(manager=manager, pin=args.pin)
        lan_ips = get_lan_ipv4_addresses()
        print("============================================================")
        print("watch_clock Local Web Collector (M06 Stage 1)")
        print(f"  Data dir : {args.data_dir.resolve()}")
        print(f"  Laptop   : http://127.0.0.1:{args.port}")
        for ip in lan_ips:
            print(f"  Wi-Fi LAN: http://{ip}:{args.port}")
        print(f"  Phone PIN: {app.state.auth_pin}")
        print("============================================================")
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    elif args.cmd == "audit":
        target: Path = args.target
        if target.is_file():
            print(json.dumps(analyze_csv_file(target), indent=2))
        else:
            results = [analyze_csv_file(p) for p in sorted(target.glob("**/*.csv"))]
            print(json.dumps(results, indent=2))
    elif args.cmd == "sync-android":
        from .android_sync import sync_android_adb

        res = sync_android_adb(args.data_dir, adb_bin=args.adb, serial=args.serial)
        print(json.dumps(res, indent=2, ensure_ascii=False))
    elif args.cmd == "import-zip":
        from .android_sync import import_session_bundle_bytes

        res = import_session_bundle_bytes(args.data_dir, args.bundle.read_bytes())
        print(json.dumps(res, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
