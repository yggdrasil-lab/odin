"""Deterministic weekly topic-watch runner across the 5 Vault watchlists."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

from ops.discord_client import DiscordClient

AUCKLAND_TZ = ZoneInfo("Pacific/Auckland")
WATCHLIST_RELATIVE_PATHS: tuple[str, ...] = (
    "second-brain/04-references/systems/Infrastructure & Homelab Watchlist.md",
    "second-brain/04-references/systems/Artificial Intelligence Watchlist.md",
    "second-brain/04-references/concepts/Software Engineering Watchlist.md",
    "second-brain/04-references/concepts/Wealth & Finance Watchlist.md",
    "second-brain/04-references/concepts/Health & Fitness Watchlist.md",
)

SCRIPTS_DIR = Path(__file__).resolve().parent / "scripts"
SWEEP_SCRIPT = SCRIPTS_DIR / "sweep_watchlist.py"
TRIAGE_SCRIPT = SCRIPTS_DIR / "triage_jev.py"

CommandRunner = Callable[[Sequence[str], str | None], str]


@dataclass(frozen=True)
class WatchlistRunResult:
    watchlist: str
    slug: str
    title: str
    status: str
    swept_count: int = 0
    material_count: int = 0
    committed_cursors: int = 0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "watchlist": self.watchlist,
            "slug": self.slug,
            "title": self.title,
            "status": self.status,
            "swept_count": self.swept_count,
            "material_count": self.material_count,
            "committed_cursors": self.committed_cursors,
            "error": self.error,
        }


def _sanitize_dashes(text: str) -> str:
    return text.replace("\u2014", "-").replace("\u2013", "-")


def _default_command_runner(cmd: Sequence[str], stdin_text: str | None = None) -> str:
    proc = subprocess.run(
        list(cmd),
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Command failed (rc={proc.returncode}): {cmd[0]} {detail}")
    return proc.stdout


def _extract_materiality_rules(watchlist_path: Path) -> str:
    if not watchlist_path.is_file():
        return "Focus on breaking changes, major releases, and benchmarks. Drop beginner tutorials."
    text = watchlist_path.read_text(encoding="utf-8", errors="replace")
    marker = "## 3. Materiality Filter"
    idx = text.find(marker)
    if idx == -1:
        return "Focus on breaking changes, major releases, and benchmarks. Drop beginner tutorials."
    section = text[idx + len(marker) :].split("\n## ", 1)[0].strip()
    return section[:1200] if section else "Focus on breaking changes and major releases."


def _format_digest(title: str, date_str: str, triage_payload: Mapping[str, Any]) -> str:
    synthesis = str(triage_payload.get("synthesis") or "").strip()
    if synthesis:
        return _sanitize_dashes(f"# {title} ({date_str})\n\n{synthesis}")
    items = triage_payload.get("items") or []
    lines = [f"# {title} ({date_str})", ""]
    for item in items:
        if not isinstance(item, Mapping):
            continue
        item_title = str(item.get("title") or "Untitled").strip()
        url = str(item.get("url") or "").strip()
        snippet = str(item.get("snippet") or "").strip().replace("\n", " ")[:220]
        bullet = f"- **{item_title}**"
        if url:
            bullet += f" ({url})"
        if snippet:
            bullet += f": {snippet}"
        lines.append(bullet)
    return _sanitize_dashes("\n".join(lines))


def _commit_pending_cursors(
    slug: str,
    pending_cursors: Mapping[str, Any],
    cursor_dir: Path,
    runner: CommandRunner,
) -> int:
    if not pending_cursors:
        return 0
    payload = json.dumps({"slug": slug, "pending_cursors": dict(pending_cursors)})
    runner(
        [
            sys.executable,
            str(SWEEP_SCRIPT),
            "--state-dir",
            str(cursor_dir),
            "--slug",
            slug,
            "--commit-pending",
            payload,
        ],
        None,
    )
    return len(pending_cursors)


def _sweep_and_triage(
    wl_path: Path,
    cursor_dir: Path,
    runner: CommandRunner,
) -> tuple[str, str, list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    sweep_raw = runner(
        [sys.executable, str(SWEEP_SCRIPT), "--path", str(wl_path), "--state-dir", str(cursor_dir), "--sweep"],
        None,
    )
    sweep_data = json.loads(sweep_raw)
    slug = str(sweep_data.get("slug") or wl_path.stem.lower())
    title = str(sweep_data.get("title") or wl_path.stem)
    items = sweep_data.get("items") or []
    pending_cursors = sweep_data.get("pending_cursors") or {}
    if not items:
        return slug, title, [], pending_cursors, {}
    rules = _extract_materiality_rules(wl_path)
    triage_raw = runner(
        [sys.executable, str(TRIAGE_SCRIPT), "--mode", "materiality", "--synthesize", "--rules", rules],
        json.dumps(items),
    )
    return slug, title, items, pending_cursors, json.loads(triage_raw)


def _process_single_watchlist(
    rel_path: str,
    vault_path: Path,
    cursor_dir: Path,
    channel_id: str,
    date_str: str,
    *,
    dry_run: bool,
    discord_client: DiscordClient | None,
    runner: CommandRunner,
) -> WatchlistRunResult:
    wl_path = vault_path / rel_path
    if not wl_path.is_file():
        return WatchlistRunResult(rel_path, "", wl_path.stem, "error", error=f"Watchlist file not found: {wl_path}")
    slug, title, items, pending_cursors, triage_data = _sweep_and_triage(wl_path, cursor_dir, runner)
    if not items:
        return WatchlistRunResult(rel_path, slug, title, "skipped_no_items", 0, 0, 0)
    passing = triage_data.get("items") or []
    if not passing:
        return WatchlistRunResult(rel_path, slug, title, "skipped_zero_material", len(items), 0, 0)
    if dry_run:
        return WatchlistRunResult(rel_path, slug, title, "dry_run", len(items), len(passing), 0)
    if discord_client is None:
        raise ValueError("DiscordClient is required when dry_run is False")
    discord_client.post_to_channel(channel_id, _format_digest(title, date_str, triage_data), title=f"{title} - {date_str}")
    committed = _commit_pending_cursors(slug, pending_cursors, cursor_dir, runner)
    return WatchlistRunResult(rel_path, slug, title, "posted", len(items), len(passing), committed)


def _resolve_watch_context(
    env: Mapping[str, str],
    dry_run: bool,
    discord_client: DiscordClient | None,
    target_date: str | None,
) -> tuple[Path, Path, str, str, DiscordClient | None]:
    vault_path = Path(env.get("VAULT_PATH") or "/app/vault")
    cursor_dir = Path(env.get("OPS_STATE_DIR") or "/opt/ops") / "topic-watches"
    channel_id = (env.get("DISCORD_CHANNEL_WATCH_ID") or "").strip()
    if not dry_run and not channel_id:
        raise ValueError("DISCORD_CHANNEL_WATCH_ID is required for topic-watch")
    date_str = target_date or datetime.now(AUCKLAND_TZ).strftime("%Y-%m-%d")
    client = discord_client if (dry_run or discord_client is not None) else DiscordClient(env.get("DISCORD_BOT_TOKEN") or "")
    return vault_path, cursor_dir, channel_id, date_str, client


def run_topic_watch(
    env: Mapping[str, str],
    *,
    dry_run: bool = False,
    discord_client: DiscordClient | None = None,
    runner: CommandRunner | None = None,
    target_date: str | None = None,
) -> dict[str, Any]:
    vault_path, cursor_dir, channel_id, date_str, client = _resolve_watch_context(env, dry_run, discord_client, target_date)
    cmd_runner = runner or _default_command_runner
    results: list[WatchlistRunResult] = []
    failures: list[str] = []
    for rel_path in WATCHLIST_RELATIVE_PATHS:
        try:
            res = _process_single_watchlist(
                rel_path, vault_path, cursor_dir, channel_id, date_str,
                dry_run=dry_run, discord_client=client, runner=cmd_runner,
            )
        except Exception as exc:
            res = WatchlistRunResult(rel_path, "", Path(rel_path).stem, "error", error=str(exc))
        results.append(res)
        if res.status == "error":
            failures.append(f"{rel_path}: {res.error}")
    if failures:
        raise RuntimeError("Topic-watch failures: " + "; ".join(failures))
    return {"job": "topic-watch", "date": date_str, "cursor_dir": str(cursor_dir), "dry_run": dry_run, "results": [r.to_dict() for r in results]}
