#!/usr/bin/env python3
"""CLI entrypoint for scheduled odin_ops jobs."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Callable, Mapping, Sequence

# Ensure repo/container root (/app) is importable when invoked as a script.
_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from ops.backlog_triage_runner import run_backlog_triage  # noqa: E402
from ops.briefing_runner import run_daily_briefing, run_executive_briefing  # noqa: E402
from ops.discord_client import DiscordClient  # noqa: E402
from ops.host_telemetry import read_host_telemetry_stdin  # noqa: E402
from ops.topic_watch_runner import run_topic_watch  # noqa: E402

DmSender = Callable[[str, str, str, str], object]


def _default_send_failure_dm(token: str, user_id: str, job_name: str, error_text: str) -> object:
    return DiscordClient(token).send_failure_dm(user_id, job_name, error_text)


def _validate_job_env(job: str, env: Mapping[str, str], dry_run: bool) -> None:
    if dry_run:
        return
    required = ["DISCORD_BOT_TOKEN"]
    if job in ("executive-briefing", "daily-briefing", "backlog-triage"):
        required.append("DISCORD_CHANNEL_INFO_ID")
    elif job == "topic-watch":
        required.append("DISCORD_CHANNEL_WATCH_ID")
    if job == "backlog-triage":
        required.extend(["MUNINN_BASE_URL", "MUNINN_MASTER_KEY"])
    missing = [key for key in required if not (env.get(key) or "").strip()]
    if missing:
        raise ValueError(f"Missing required environment variables for {job}: {', '.join(missing)}")


def _dispatch_job(
    args: argparse.Namespace,
    env: Mapping[str, str],
) -> dict[str, object]:
    if args.job == "topic-watch":
        return run_topic_watch(env, dry_run=args.dry_run)
    if args.job == "backlog-triage":
        return run_backlog_triage(env, dry_run=args.dry_run)
    if not args.host_telemetry_stdin:
        raise ValueError(f"{args.job} requires --host-telemetry-stdin")
    snapshot = read_host_telemetry_stdin()
    if args.job == "executive-briefing":
        return run_executive_briefing(env, snapshot, dry_run=args.dry_run)
    return run_daily_briefing(env, snapshot, dry_run=args.dry_run)


def _notify_failure_safely(
    env: Mapping[str, str],
    job_name: str,
    error_text: str,
    dm_sender: DmSender,
) -> None:
    token = (env.get("DISCORD_BOT_TOKEN") or "").strip()
    user_id = (env.get("DISCORD_USER_ID") or "").strip()
    if not token or not user_id:
        print(f"[odin_ops] Failure DM skipped for {job_name}: missing DISCORD_BOT_TOKEN or DISCORD_USER_ID", file=sys.stderr)
        return
    try:
        dm_sender(token, user_id, job_name, error_text)
    except Exception as dm_exc:
        print(f"[odin_ops] Failed sending failure DM for {job_name}: {dm_exc}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Standalone odin_ops scheduled job runner.")
    parser.add_argument(
        "job",
        choices=["executive-briefing", "daily-briefing", "topic-watch", "backlog-triage"],
        help="Scheduled job to execute",
    )
    parser.add_argument(
        "--host-telemetry-stdin",
        action="store_true",
        help="Read Gaia host Docker/disk/git telemetry JSON from stdin",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Render output without writing journal entries, posting to Discord, or committing cursors",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    dm_sender: DmSender | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    resolved_env = os.environ if env is None else env
    sender = dm_sender or _default_send_failure_dm
    try:
        _validate_job_env(args.job, resolved_env, args.dry_run)
        result = _dispatch_job(args, resolved_env)
    except Exception as exc:
        print(f"[odin_ops] ERROR ({args.job}): {exc}", file=sys.stderr)
        if not args.dry_run:
            _notify_failure_safely(resolved_env, args.job, str(exc), sender)
        return 1
    if args.dry_run and isinstance(result.get("markdown"), str):
        print(result["markdown"])
    else:
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
