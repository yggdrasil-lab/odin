#!/usr/bin/env python3
"""One-shot collector for Daily Morning Briefing & Swarm Standup.

Gathers Swarm service health, host disk usage, aether-net IPAM count,
Eir biometrics, and last-24h Forge git commits in a single execution.
"""

# ============================================================================
# 1. IMPORTS & CONSTANTS
# ============================================================================
import argparse
from dataclasses import asdict, dataclass, field
import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Sequence
import urllib.request
from zoneinfo import ZoneInfo

AUCKLAND_TZ = ZoneInfo("Pacific/Auckland")
KRATOS_INTERNAL_URLS = [
    os.environ.get("KRATOS_API_URL", "").rstrip("/"),
    "http://kratos_kratos-api:8000",
    "http://kratos-api:8000",
]
OPT_OUT_INSTRUCTION = "Reply 'dismiss' to remove, or 'correct: <activity>' to re-tag"


# ============================================================================
# 2. DOMAIN MODELS (Pure Data - Zero I/O)
# ============================================================================
@dataclass(frozen=True)
class SwarmFleetSummary:
    total_services: int
    unhealthy: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class BriefingMetricsReport:
    swarm: SwarmFleetSummary
    storage: list[str]
    aether_net_containers: int | str
    recent_forge_commits: list[str]
    biometrics: dict[str, Any]
    prior_day_biometrics: dict[str, Any]
    auto_attached_workout: dict[str, Any] | None = None
    prior_day_kratos_sessions: list[dict[str, Any]] = field(default_factory=list)


# ============================================================================
# 3. GATEWAY / ADAPTER (Docker, Git & Eir HTTP Probes)
# ============================================================================
class BriefingCollectorGateway:
    """Executes bounded probes across Docker Swarm, Git, and Eir API."""

    def __init__(self) -> None:
        env_vault = os.environ.get("VAULT_PATH") or os.environ.get("OBSIDIAN_VAULT_PATH")
        if env_vault:
            self.vault_root = Path(env_vault)
        else:
            self.vault_root = (
                Path("/opt/atlas/vault")
                if Path("/opt/atlas/vault").is_dir()
                else Path("/app/vault")
            )

    def run_short(self, cmd: Sequence[str], timeout: int = 5) -> str:
        env = os.environ.copy()
        env["GIT_OPTIONAL_LOCKS"] = "0"
        try:
            res = subprocess.run(
                ["timeout", str(timeout), *cmd],
                capture_output=True,
                text=True,
                env=env,
            )
            return res.stdout.strip()
        except Exception:
            return ""

    def fetch_swarm_services_raw(self) -> str:
        return self.run_short(["docker", "service", "ls", "--format", "{{.Name}}\t{{.Replicas}}"])

    def fetch_storage_lines(self) -> list[str]:
        targets = ["df", "-h", "/", "/opt/data"] if Path("/opt/data").exists() else ["df", "-h", "/"]
        df_out = self.run_short(targets)
        return df_out.splitlines()[1:] if df_out else []

    def fetch_aether_net_count(self) -> int | str:
        net_out = self.run_short(
            ["docker", "network", "inspect", "aether-net", "--format", "{{len .Containers}}"]
        )
        return int(net_out) if net_out.isdigit() else net_out

    def fetch_recent_forge_commits(self, hours: int) -> list[str]:
        commits: list[str] = []
        forge_dir = self.vault_root / "Forge"
        if not forge_dir.is_dir():
            return commits
        for repo in sorted(forge_dir.iterdir()):
            if repo.is_dir() and (repo / ".git").exists():
                log_out = self.run_short([
                    "git",
                    "--no-pager",
                    "-C",
                    str(repo),
                    "log",
                    f"--since={hours} hours ago",
                    "--oneline",
                    "--no-merges",
                ])
                for cline in log_out.splitlines():
                    if cline.strip():
                        commits.append(f"[{repo.name}] {cline.strip()}")
        return commits

    def fetch_eir_biometrics(self, date_str: str) -> dict[str, Any]:
        eir_base = os.environ.get("EIR_API_URL", "http://eir-api:8000").rstrip("/")
        url = f"{eir_base}/biometrics/daily/{date_str}"
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "Yggdrasil-DailyBriefing/1.0"}
            )
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception:
            pass
        return {}

    def fetch_kratos_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        path = f"/sessions?limit={limit}"
        for base in [u for u in KRATOS_INTERNAL_URLS if u]:
            url = f"{base}{path}"
            try:
                req = urllib.request.Request(
                    url, headers={"User-Agent": "Yggdrasil-DailyBriefing/1.0"}
                )
                with urllib.request.urlopen(req, timeout=2.5) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        if isinstance(data, list):
                            return data
            except Exception:
                pass
        return []

    def read_journal_text(self, date_str: str) -> str:
        try:
            dt = datetime.datetime.strptime(date_str, "%Y-%m-%d")
            j_path = (
                self.vault_root
                / "second-brain"
                / "03-journals"
                / "daily"
                / dt.strftime("%Y")
                / dt.strftime("%m")
                / f"{date_str}.md"
            )
            if j_path.exists():
                return j_path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            pass
        return ""


# ============================================================================
# 4. PURE BUSINESS LOGIC & CORRELATORS (Zero I/O, Zero Print)
# ============================================================================
def parse_swarm_summary(svc_out: str) -> SwarmFleetSummary:
    svcs = [line.split("\t") for line in svc_out.splitlines() if "\t" in line]
    unhealthy: list[str] = []
    for item in svcs:
        if len(item) == 2:
            rep_pair = item[1].split(" ")[0]
            if "/" in rep_pair:
                cur, des = rep_pair.split("/", 1)
                if cur != des:
                    unhealthy.append(item[0])
    return SwarmFleetSummary(total_services=len(svcs), unhealthy=unhealthy)


def extract_planned_daily_split(journal_markdown: str) -> str:
    pattern = (
        r"Daily Split:.*?(?:is|:\s*)\s*"
        r"(?:(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday):\s*)?"
        r"\[\[?([^\]\(\n\r]+)\]?\]?"
    )
    match = re.search(pattern, journal_markdown, re.IGNORECASE)
    return match.group(1).strip() if match else ""


def _parse_iso_datetime(
    value: str | None,
    default_tz: ZoneInfo = AUCKLAND_TZ,
) -> datetime.datetime | None:
    if not value:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
        return dt
    except Exception:
        return None


def filter_kratos_sessions_by_date(
    sessions: Sequence[dict[str, Any]],
    target_date: str,
    tz: ZoneInfo = AUCKLAND_TZ,
) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    for session in sessions:
        dt = _parse_iso_datetime(session.get("started_at"), default_tz=tz)
        if dt is not None and dt.astimezone(tz).date().isoformat() == target_date:
            matched.append(session)
    return matched


def _parse_kratos_session_intervals(
    sessions: Sequence[dict[str, Any]],
) -> list[tuple[datetime.datetime, datetime.datetime]]:
    intervals: list[tuple[datetime.datetime, datetime.datetime]] = []
    for s in sessions:
        dt_s = _parse_iso_datetime(s.get("started_at"))
        if dt_s is None:
            continue
        dt_e = _parse_iso_datetime(s.get("ended_at"))
        if dt_e is None:
            dur = (s.get("extra") or {}).get("duration_minutes") or 30
            dt_e = dt_s + datetime.timedelta(minutes=dur)
        intervals.append((dt_s, dt_e))
    return intervals


def _is_detected_workout_covered_by_kratos(
    detected: dict[str, Any],
    intervals: Sequence[tuple[datetime.datetime, datetime.datetime]],
) -> bool:
    if not intervals:
        return False
    dt_w_start = _parse_iso_datetime(detected.get("started_at"))
    if dt_w_start is None:
        return False
    dur = detected.get("duration_minutes", 30)
    dt_w_end = _parse_iso_datetime(detected.get("ended_at")) or (
        dt_w_start + datetime.timedelta(minutes=dur)
    )
    for ex_start, ex_end in intervals:
        if abs((dt_w_start - ex_start).total_seconds()) < 900:
            return True
        overlap_sec = (min(dt_w_end, ex_end) - max(dt_w_start, ex_start)).total_seconds()
        if overlap_sec >= 600:
            return True
    return False


def reconcile_detected_workouts(
    bio: dict[str, Any],
    kratos_sessions: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    if not isinstance(bio, dict):
        return bio
    detected_list = bio.get("detected_workouts")
    if not detected_list or not kratos_sessions:
        return bio
    intervals = _parse_kratos_session_intervals(kratos_sessions)
    if not intervals:
        return bio
    remaining: list[dict[str, Any]] = []
    superseded: list[dict[str, Any]] = []
    for w in detected_list:
        if _is_detected_workout_covered_by_kratos(w, intervals):
            superseded.append(w)
        else:
            remaining.append(w)
    if not superseded:
        return bio
    updated = dict(bio)
    updated["detected_workouts"] = remaining
    existing_superseded = list(bio.get("superseded_detected_workouts") or [])
    updated["superseded_detected_workouts"] = existing_superseded + superseded
    return updated


def correlate_unlogged_workout(
    yesterday_str: str,
    yesterday_bio: dict[str, Any],
    planned_activity: str,
    kratos_sessions: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    if yesterday_bio.get("workout"):
        return None

    all_sessions = list(kratos_sessions or ())
    yesterday_sessions = filter_kratos_sessions_by_date(all_sessions, yesterday_str)
    intervals = _parse_kratos_session_intervals(all_sessions)
    detected_list = yesterday_bio.get("detected_workouts") or []
    uncovered_detected = [
        w for w in detected_list if not _is_detected_workout_covered_by_kratos(w, intervals)
    ]
    is_active_plan = bool(planned_activity and "rest" not in planned_activity.lower())

    if uncovered_detected:
        top_detected = max(
            uncovered_detected,
            key=lambda w: (w.get("duration_minutes", 0), w.get("avg_hr_bpm", 0)),
        )
        activity_name = planned_activity if is_active_plan else "Unscheduled Sport / Cardio"
        return {
            "date": yesterday_str,
            "activity": activity_name,
            "started_at": top_detected.get("started_at"),
            "ended_at": top_detected.get("ended_at"),
            "duration_minutes": top_detected.get("duration_minutes", 60),
            "active_energy_kcal": top_detected.get("active_energy_kcal", 400),
            "avg_hr": top_detected.get("avg_hr_bpm"),
            "opt_out_instruction": OPT_OUT_INSTRUCTION,
        }

    if yesterday_sessions:
        return None

    if (yesterday_bio.get("active_energy_kcal") or 0) >= 350 and is_active_plan:
        return {
            "date": yesterday_str,
            "activity": planned_activity,
            "duration_minutes": 60,
            "active_energy_kcal": yesterday_bio.get("active_energy_kcal"),
            "opt_out_instruction": OPT_OUT_INSTRUCTION,
        }
    return None


# ============================================================================
# 5. PRESENTATION & CLI ENTRYPOINT
# ============================================================================
def render_metrics_summary(report: BriefingMetricsReport, hours: int) -> str:
    unhealthy_str = report.swarm.unhealthy or "None"
    lines = [
        f"=== 1. Swarm Fleet: {report.swarm.total_services} services | Unhealthy: {unhealthy_str} ===",
        f"=== 2. Storage & IPAM (aether-net endpoints: {report.aether_net_containers}) ===",
    ]
    for sline in report.storage:
        lines.append(f"  {sline}")

    lines.append(f"=== 3. Forge Commits (Last {hours}h: {len(report.recent_forge_commits)}) ===")
    for commit in report.recent_forge_commits[:15]:
        lines.append(f"  - {commit}")

    lines.append("=== 4. Eir Biometrics & Recovery Telemetry ===")
    bio = report.biometrics
    y_bio = report.prior_day_biometrics
    if bio and any(bio.values()):
        lines.extend([
            f"  Date: {bio.get('date')} | Weight: {bio.get('latest_weight_kg')}kg ({bio.get('latest_body_fat_pct')}% fat)",
            f"  Sleep: {bio.get('sleep_duration_hours')}h (Deep: {bio.get('sleep_deep_hours')}h) | HRV: {bio.get('hrv_ms')}ms | RHR: {bio.get('resting_hr_bpm')}bpm",
            f"  Activity: {bio.get('active_energy_kcal')} kcal | Steps: {bio.get('step_count')}",
        ])

        fasting = bio.get("fasting")
        if fasting:
            notes_str = f" - \"{fasting.get('notes')}\"" if fasting.get("notes") else ""
            win = fasting.get("payload", {}).get("target_window", "standard")
            lines.append(f"  Fasting ({bio.get('date')}): {fasting.get('rating')} ({win}){notes_str}")

        workout = bio.get("workout") or y_bio.get("workout")
        w_date = bio.get("date") if bio.get("workout") else y_bio.get("date", "yesterday")
        if workout:
            payload = workout.get("payload") or {}
            routine = payload.get("routine_name", "Workout")
            vol = payload.get("total_volume_kg", 0)
            dur = payload.get("duration_minutes", 0)
            notes_str = f" - Notes: \"{workout.get('notes')}\"" if workout.get("notes") else ""
            lines.append(
                f"  Prior Workout ({w_date}): {routine} ({dur}m, {vol}kg) - Effort: {workout.get('rating')}{notes_str}"
            )

        for ks in report.prior_day_kratos_sessions:
            extra = ks.get("extra") or {}
            name = (
                extra.get("routine_name")
                or extra.get("activity_name")
                or extra.get("activity_type")
                or "Workout"
            )
            dur = extra.get("duration_minutes")
            kcal = extra.get("active_energy_kcal")
            avg_hr = extra.get("avg_hr") or extra.get("avg_hr_bpm")
            details = [
                f"{dur}m" if dur is not None else None,
                f"{kcal} kcal" if kcal is not None else None,
                f"avg HR {avg_hr} bpm" if avg_hr is not None else None,
            ]
            detail_str = ", ".join(d for d in details if d)
            suffix = f" ({detail_str})" if detail_str else ""
            ks_date = y_bio.get("date", "yesterday")
            lines.append(f"  Prior Kratos Session ({ks_date}): {name}{suffix}")

        wellness = bio.get("wellness") or y_bio.get("wellness")
        if wellness:
            notes_str = f" - Notes: \"{wellness.get('notes')}\"" if wellness.get("notes") else ""
            lines.append(
                f"  Wellness Feedback: Readiness: {wellness.get('rating')}, Soreness: {wellness.get('score')}{notes_str}"
            )

        auto_w = report.auto_attached_workout
        if auto_w:
            lines.extend([
                f"  ⚡ Auto-Attached Workout ({auto_w['date']}): {auto_w['activity']} (~{auto_w.get('duration_minutes')}m, {auto_w.get('active_energy_kcal')} kcal)",
                f"     Opt-Out: {auto_w['opt_out_instruction']}",
            ])
    else:
        lines.append("  (No biometrics recorded yet for today)")

    return "\n".join(lines)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect all Daily Briefing homelab and git standup metrics."
    )
    parser.add_argument(
        "--hours", type=int, default=24, help="Git commit lookback window in hours (default: 24)"
    )
    parser.add_argument("--json", action="store_true", help="Output JSON")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    gateway = BriefingCollectorGateway()

    now = datetime.datetime.now(AUCKLAND_TZ)
    today_str = now.strftime("%Y-%m-%d")
    yesterday_str = (now - datetime.timedelta(days=1)).strftime("%Y-%m-%d")

    swarm = parse_swarm_summary(gateway.fetch_swarm_services_raw())
    storage = gateway.fetch_storage_lines()
    aether_cnt = gateway.fetch_aether_net_count()
    commits = gateway.fetch_recent_forge_commits(args.hours)
    bio_today = gateway.fetch_eir_biometrics(today_str)
    bio_yesterday = gateway.fetch_eir_biometrics(yesterday_str)
    kratos_sessions = gateway.fetch_kratos_sessions(limit=50)
    kratos_sessions_yesterday = filter_kratos_sessions_by_date(kratos_sessions, yesterday_str)
    bio_today = reconcile_detected_workouts(bio_today, kratos_sessions)
    bio_yesterday = reconcile_detected_workouts(bio_yesterday, kratos_sessions)

    planned_split = extract_planned_daily_split(gateway.read_journal_text(yesterday_str))
    auto_workout = correlate_unlogged_workout(
        yesterday_str,
        bio_yesterday,
        planned_split,
        kratos_sessions=kratos_sessions,
    )

    report = BriefingMetricsReport(
        swarm=swarm,
        storage=storage,
        aether_net_containers=aether_cnt,
        recent_forge_commits=commits,
        biometrics=bio_today,
        prior_day_biometrics=bio_yesterday,
        auto_attached_workout=auto_workout,
        prior_day_kratos_sessions=kratos_sessions_yesterday,
    )

    if args.json:
        print(json.dumps(asdict(report), indent=2, ensure_ascii=False))
    else:
        print(render_metrics_summary(report, args.hours))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
