"""CLI entry point for M08.2 sync precompute & M08.3 Ground Truth web verifier."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .store import GroundTruthStore
from .web_app import create_gt_app


def main() -> None:
    parser = argparse.ArgumentParser(description="watch_clock M08.2/M08.3 Video-IMU Ground Truth Verifier")
    sub = parser.add_subparsers(dest="cmd")

    p_web = sub.add_parser("web", help="Launch local Ground Truth Web Verifier")
    p_web.add_argument("--host", default="127.0.0.1")
    p_web.add_argument("--port", type=int, default=8080)
    p_web.add_argument("--dataset-root", type=Path, default=Path("dataset"))

    p_sync = sub.add_parser("sync-all", help="Run M08.2 auto-sync proposals for all manifest trials")
    p_sync.add_argument("--dataset-root", type=Path, default=Path("dataset"))
    p_sync.add_argument("--force", action="store_true")

    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--dataset-root", type=Path, default=Path("dataset"))

    args = parser.parse_args()
    if args.cmd == "sync-all":
        store = GroundTruthStore(dataset_root=args.dataset_root)
        summary = []
        for t in store.list_trials():
            tid = t["trial_id"]
            prop = store.compute_or_get_sync_proposal(tid, force_recompute=args.force)
            if prop:
                summary.append({
                    "trial_id": tid,
                    "offset_s": prop["offset_s"],
                    "drift_s_per_s": prop["drift_s_per_s"],
                    "imu_steady": [prop["imu_start_s"], prop["imu_end_s"]],
                    "video_steady": [prop["video_start_s"], prop["video_end_s"]],
                    "sync_confidence": prop["sync_confidence"],
                    "cadence_hz": prop["cadence_hz"],
                    "est_steps_steady": prop["estimated_steps_steady"],
                })
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return

    import uvicorn

    app = create_gt_app(dataset_root=args.dataset_root)
    print("============================================================")
    print("watch_clock Ground Truth Verifier (M08.2 / M08.3)")
    print(f"  Dataset  : {args.dataset_root.resolve()}")
    print(f"  Web URL  : http://{args.host}:{args.port}/gt")
    print("============================================================")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
