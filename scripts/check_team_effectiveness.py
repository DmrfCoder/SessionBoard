#!/usr/bin/env python3
"""Read-only CLI check for multi-agent orchestration effectiveness & silent regressions."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tatai import paths
from tatai.core.orchestration import effectiveness


def _resolve_data_dir(explicit: Optional[str]) -> Path:
    if explicit and explicit.strip():
        return Path(explicit.strip()).expanduser()
    env_dir = (os.environ.get("BOARD_DATA_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path(paths.DATA_DIR)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Inspect multi-agent orchestration effectiveness and silent-fallback alerts."
    )
    parser.add_argument("--data-dir", default=None, help="Override Tower data directory (read-only)")
    parser.add_argument(
        "--window-days",
        type=int,
        default=effectiveness.DEFAULT_WINDOW_DAYS,
        help=f"Comparison window length in days (1..{effectiveness.MAX_WINDOW_DAYS})",
    )
    parser.add_argument(
        "--split-at",
        type=float,
        default=None,
        help="Optional Unix timestamp splitting baseline and current windows",
    )
    parser.add_argument("--preset", default=None, help="Optional team preset ID or name filter")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output full JSON report")
    parser.add_argument(
        "--only-alert",
        action="store_true",
        help="Suppress output unless overall_grade is yellow or red",
    )
    parser.add_argument(
        "--exit-nonzero-on-alert",
        action="store_true",
        help="Exit with code 2 when overall_grade is yellow or red",
    )
    parser.add_argument(
        "--save-snapshot",
        action="store_true",
        help="Atomically persist snapshot to <data_dir>/orchestration_baselines/effectiveness_latest.json",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    data_dir = _resolve_data_dir(args.data_dir)
    try:
        report = effectiveness.build_effectiveness_report(
            data_dir=data_dir,
            window_days=args.window_days,
            split_at=args.split_at,
            preset=args.preset,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.save_snapshot:
        effectiveness.save_snapshot(report, data_dir=data_dir)

    grade = str(report.get("overall_grade") or "insufficient_sample")
    is_alert = grade in ("yellow", "red")

    if args.as_json:
        if not args.only_alert or is_alert:
            print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        summary = effectiveness.render_chinese_summary(report, only_alert=args.only_alert)
        if summary:
            print(summary)

    if args.exit_nonzero_on_alert and is_alert:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
