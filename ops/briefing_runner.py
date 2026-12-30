"""Scheduled briefing runners for executive-briefing (06:15) and daily-briefing (10:00)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

from ops.discord_client import DiscordClient
from ops.host_telemetry import HostTelemetrySnapshot, render_disk_lines
from ops.scripts import briefing_triage as bt
from ops.scripts import morning_copilot_aggregator as mca

logger = logging.getLogger("odin-ops-briefing")
AUCKLAND_TZ = ZoneInfo("Pacific/Auckland")
SLEEP_BOUNDARY_HOURS = 6


def _sanitize_dashes(text: str) -> str:
    return text.replace("\u2014", "-").replace("\u2013", "-")


def get_auckland_date(now_utc: datetime | None = None) -> str:
    """Return Auckland journal date using the 06:00 local sleep boundary."""
    instant = now_utc or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    local_dt = instant.astimezone(AUCKLAND_TZ) - timedelta(hours=SLEEP_BOUNDARY_HOURS)
    return local_dt.strftime("%Y-%m-%d")


def persist_journal_section(vault_path: Path, date_str: str, markdown: str) -> Path:
    """Append a rendered briefing section to today's Auckland Obsidian journal."""
    dt = datetime.strptime(date_str, "%Y-%m-%d").date()
    journal_dir = vault_path / "second-brain" / "03-journals" / "daily" / dt.strftime("%Y") / dt.strftime("%m")
    journal_dir.mkdir(parents=True, exist_ok=True)
    journal_path = journal_dir / f"{date_str}.md"
    clean_md = _sanitize_dashes(markdown).strip()
    if journal_path.exists():
        with journal_path.open("a", encoding="utf-8") as handle:
            handle.write(f"\n\n{clean_md}\n")
    else:
        journal_path.write_text(f"# {date_str}\n\n{clean_md}\n", encoding="utf-8")
    return journal_path


def _snapshot_to_odin_telemetry(snapshot: HostTelemetrySnapshot) -> mca.OdinTelemetry:
    data = snapshot.to_odin_telemetry_dict()
    return mca.OdinTelemetry(
        swarm_total_services=data["swarm_total_services"],
        swarm_healthy_services=data["swarm_healthy_services"],
        swarm_degraded_services=data["swarm_degraded_services"],
        overlay_ipam=data["overlay_ipam"],
    )


def _has_populated_biometrics(eir: mca.EirTelemetry) -> bool:
    if eir.recovery_tier == "unpopulated":
        return False
    return any(
        val is not None
        for val in (
            eir.sleep_duration_hours,
            eir.effective_hrv_ms,
            eir.hrv_ms,
            eir.resting_hr_bpm,
            eir.weight_kg,
        )
    )


def _render_recovery_block(eir: mca.EirTelemetry, kratos: mca.KratosTelemetry) -> list[str]:
    lines = ["## Training Directive & Recovery"]
    if _has_populated_biometrics(eir):
        lines.extend(mca._render_biometrics_lines(eir, kratos))
        return lines
    lines.append("- **Biometrics pending**: Telemetry not yet synced from Apple Watch / Eir.")
    lines.append(f"- **Scheduled Split**: {kratos.today_activity}")
    if kratos.badminton_buffer_note:
        lines.append(f"- **Athletic Buffer**: {kratos.badminton_buffer_note}")
    return lines


def _default_commit_triager(commit_lines: Sequence[str]) -> tuple[list[str], str | None]:
    if not commit_lines:
        return [], None
    gateway = bt.MuninnJevGateway()
    if not gateway.resolve_api_key():
        logger.warning("MUNINN_MASTER_KEY unset; skipping Jev commit triage and synthesis.")
        return list(commit_lines), None
    evaluated = bt.filter_commit_materiality(list(commit_lines), gateway=gateway)
    material = [item["commit"] for item in evaluated if item.get("material")]
    synthesis = bt.synthesize_standup_commits(material, gateway=gateway) if material else None
    return material, synthesis


def _render_standup_block(
    snapshot: HostTelemetrySnapshot,
    triager: Callable[[Sequence[str]], tuple[list[str], str | None]],
) -> list[str]:
    lines = ["## Forge Standup Prep (24h)"]
    commit_lines = [commit.format_line() for commit in snapshot.forge_commits_24h]
    if not commit_lines:
        lines.append("- No Forge commits recorded in the last 24 hours.")
        return lines
    material, synthesis = triager(commit_lines)
    if synthesis:
        lines.append(synthesis.strip())
        return lines
    selected = material or commit_lines
    lines.append(f"- **{len(selected)} commit(s)** ({len(commit_lines)} total in 24h):")
    for line in selected[:15]:
        lines.append(f"  - {line}")
    return lines


def _render_executive_markdown(
    report: mca.MorningCopilotReport,
    snapshot: HostTelemetrySnapshot,
) -> str:
    base_md = mca.generate_executive_markdown(report, section="executive")
    disk_block = "\n".join(["## Host Disk Usage", *render_disk_lines(snapshot.disk_usage)])
    marker = "## 🔍 Operational Review & Run Frictions"
    if marker in base_md:
        head, tail = base_md.split(marker, 1)
        combined = f"{head.rstrip()}\n\n{disk_block}\n\n{marker}{tail}"
    else:
        combined = f"{base_md.rstrip()}\n\n{disk_block}"
    return _sanitize_dashes(combined)


def _render_daily_markdown(
    date_str: str,
    eir: mca.EirTelemetry,
    kratos: mca.KratosTelemetry,
    snapshot: HostTelemetrySnapshot,
    triager: Callable[[Sequence[str]], tuple[list[str], str | None]],
) -> str:
    odin = _snapshot_to_odin_telemetry(snapshot)
    sections = [
        f"# 🌅 Daily Briefing - {date_str}",
        "",
        *_render_recovery_block(eir, kratos),
        "",
        *mca._render_swarm_lines(odin),
        "## Host Disk Usage",
        *render_disk_lines(snapshot.disk_usage),
        "",
        *_render_standup_block(snapshot, triager),
    ]
    return _sanitize_dashes("\n".join(sections)).strip()


def _deliver_briefing(
    env: Mapping[str, str],
    date_str: str,
    title: str,
    markdown: str,
    *,
    dry_run: bool,
    discord_client: DiscordClient | None,
) -> dict[str, Any]:
    if dry_run:
        return {"journal_path": None, "discord": None}
    vault_path = Path(env.get("VAULT_PATH") or "/app/vault")
    channel_id = (env.get("DISCORD_CHANNEL_INFO_ID") or "").strip()
    if not channel_id:
        raise ValueError("DISCORD_CHANNEL_INFO_ID is required for briefing delivery")
    client = discord_client or DiscordClient(env.get("DISCORD_BOT_TOKEN") or "")
    journal_path = persist_journal_section(vault_path, date_str, markdown)
    discord_res = client.post_to_channel(channel_id, markdown, title=title)
    return {"journal_path": str(journal_path), "discord": discord_res}


def _build_executive_report(
    env: Mapping[str, str],
    snapshot: HostTelemetrySnapshot,
    date_str: str,
    plutus_fetcher: Callable[[str, str], mca.PlutusTelemetry] | None,
    chronos_fetcher: Callable[[str, str], mca.ChronosSummary] | None,
    odysseus_fetcher: Callable[[str, str | None, str | None], mca.OdysseusTravelDigest] | None,
) -> mca.MorningCopilotReport:
    plutus = (plutus_fetcher or mca.fetch_plutus_telemetry)(env.get("PLUTUS_API_URL") or mca.DEFAULT_PLUTUS_URL, date_str)
    chronos = (chronos_fetcher or mca.fetch_chronos_summary)(env.get("CHRONOS_API_URL") or mca.DEFAULT_CHRONOS_URL, date_str)
    odysseus = (odysseus_fetcher or mca._fetch_odysseus_section)(
        date_str,
        env.get("ODYSSEUS_MCP_URL") or mca.DEFAULT_ODYSSEUS_MCP_URL,
        env.get("ODYSSEUS_MCP_TOKEN"),
    )
    return mca.MorningCopilotReport(
        date=date_str,
        eir=mca.EirTelemetry(date=date_str, recovery_tier="unpopulated"),
        kratos=mca.KratosTelemetry(date=date_str, iso_week=mca.resolve_iso_week(date_str)),
        plutus=plutus,
        odin=_snapshot_to_odin_telemetry(snapshot),
        chronos=chronos,
        odysseus=odysseus,
    )


def run_executive_briefing(
    env: Mapping[str, str],
    snapshot: HostTelemetrySnapshot,
    *,
    dry_run: bool = False,
    target_date: str | None = None,
    discord_client: DiscordClient | None = None,
    plutus_fetcher: Callable[[str, str], mca.PlutusTelemetry] | None = None,
    chronos_fetcher: Callable[[str, str], mca.ChronosSummary] | None = None,
    odysseus_fetcher: Callable[[str, str | None, str | None], mca.OdysseusTravelDigest] | None = None,
) -> dict[str, Any]:
    date_str = target_date or get_auckland_date()
    report = _build_executive_report(env, snapshot, date_str, plutus_fetcher, chronos_fetcher, odysseus_fetcher)
    markdown = _render_executive_markdown(report, snapshot)
    delivery = _deliver_briefing(
        env, date_str, f"Morning Executive Copilot - {date_str}", markdown,
        dry_run=dry_run, discord_client=discord_client,
    )
    return {"job": "executive-briefing", "date": date_str, "dry_run": dry_run, "markdown": markdown, **delivery}


def run_daily_briefing(
    env: Mapping[str, str],
    snapshot: HostTelemetrySnapshot,
    *,
    dry_run: bool = False,
    target_date: str | None = None,
    discord_client: DiscordClient | None = None,
    eir_fetcher: Callable[[str, str], mca.EirTelemetry] | None = None,
    kratos_fetcher: Callable[[str, str, str], mca.KratosTelemetry] | None = None,
    commit_triager: Callable[[Sequence[str]], tuple[list[str], str | None]] | None = None,
) -> dict[str, Any]:
    date_str = target_date or get_auckland_date()
    eir_fn = eir_fetcher or mca.fetch_eir_telemetry
    kratos_fn = kratos_fetcher or mca.fetch_kratos_telemetry
    triager = commit_triager or _default_commit_triager
    eir = eir_fn(env.get("EIR_API_URL") or mca.DEFAULT_EIR_URL, date_str)
    kratos = kratos_fn(
        env.get("KRATOS_API_URL") or mca.DEFAULT_KRATOS_URL,
        date_str,
        eir.recovery_tier,
    )
    markdown = _render_daily_markdown(date_str, eir, kratos, snapshot, triager)
    delivery = _deliver_briefing(
        env,
        date_str,
        f"Daily Briefing - {date_str}",
        markdown,
        dry_run=dry_run,
        discord_client=discord_client,
    )
    return {
        "job": "daily-briefing",
        "date": date_str,
        "dry_run": dry_run,
        "biometrics_populated": _has_populated_biometrics(eir),
        "markdown": markdown,
        **delivery,
    }
