"""Monthly read-only Jev backlog triage runner for second-brain/02-efforts/backlog."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
import json
from pathlib import Path
import re
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

from ops.discord_client import DiscordClient

AUCKLAND_TZ = ZoneInfo("Pacific/Auckland")
DEFAULT_JEV_MODEL = "jev-decision"
USER_AGENT = "Yggdrasil-OdinOps/1.0 (BacklogTriage)"
VALID_VERDICTS = ("promote", "keep", "prune_candidate")
REVIEW_REL_DIR = Path("second-brain") / "03-journals" / "reviews"

Opener = Callable[..., Any]
JevCaller = Callable[[Sequence[dict[str, str]]], str]


class BacklogTriageError(RuntimeError):
    """Raised when backlog triage configuration, vault inputs, or Muninn calls fail."""


@dataclass(frozen=True)
class AreaGoal:
    slug: str
    title: str
    priority: str
    summary: str


@dataclass(frozen=True)
class BacklogEffort:
    slug: str
    title: str
    area: str
    priority: str
    updated_date: str
    objective: str
    goal: str
    rel_link: str


@dataclass(frozen=True)
class TriageVerdict:
    effort: BacklogEffort
    verdict: str
    aligned_with_areas: bool
    alignment_score: int
    stale: bool
    rationale: str


def _to_ascii(text: str) -> str:
    replacements = {
        "\u2014": "-",
        "\u2013": "-",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2026": "...",
    }
    cleaned = text
    for src, dst in replacements.items():
        cleaned = cleaned.replace(src, dst)
    ascii_only = cleaned.encode("ascii", errors="ignore").decode("ascii")
    return re.sub(r"\s+", " ", ascii_only).strip()


def _split_frontmatter(raw: str) -> tuple[dict[str, str], str]:
    normalized = raw.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return {}, normalized
    parts = normalized.split("\n---\n", 1)
    if len(parts) != 2:
        return {}, normalized
    meta: dict[str, str] = {}
    for line in parts[0].splitlines()[1:]:
        if ":" not in line or line.startswith(" "):
            continue
        key, val = line.split(":", 1)
        meta[key.strip()] = val.strip().strip('"').strip("'")
    return meta, parts[1]


def _extract_heading_title(body: str, fallback: str) -> str:
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return _to_ascii(stripped[2:])
    return _to_ascii(fallback)


def _extract_section(body: str, heading: str) -> str:
    target = f"## {heading.lower()}"
    lines = body.splitlines()
    captured: list[str] = []
    inside = False
    for line in lines:
        stripped = line.strip()
        if stripped.lower() == target:
            inside = True
            continue
        if inside and stripped.startswith("## "):
            break
        if inside and stripped:
            captured.append(stripped)
    return _to_ascii(" ".join(captured))


def _extract_area_summary(body: str) -> str:
    lines: list[str] = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("# "):
            continue
        if stripped.startswith("## "):
            break
        lines.append(stripped)
    return _to_ascii(" ".join(lines))[:280]


def load_area_goals(vault_path: Path) -> list[AreaGoal]:
    areas_dir = vault_path / "second-brain" / "01-areas"
    if not areas_dir.is_dir():
        raise BacklogTriageError(f"Missing areas directory: {areas_dir}")
    area_files = sorted(areas_dir.glob("*.md"))
    if not area_files:
        raise BacklogTriageError(f"No area MOC markdown files found in: {areas_dir}")
    goals: list[AreaGoal] = []
    for path in area_files:
        meta, body = _split_frontmatter(path.read_text(encoding="utf-8"))
        slug = _to_ascii(meta.get("area") or path.stem)
        title = _extract_heading_title(body, path.stem)
        priority = _to_ascii(meta.get("priority") or "")
        summary = _extract_area_summary(body)
        goals.append(AreaGoal(slug=slug, title=title, priority=priority, summary=summary))
    return goals


def _parse_backlog_effort(path: Path, vault_path: Path) -> BacklogEffort:
    meta, body = _split_frontmatter(path.read_text(encoding="utf-8"))
    dir_name = path.parent.name
    title = _extract_heading_title(body, dir_name)
    objective = _extract_section(body, "Objective")[:320]
    goal = _extract_section(body, "Goal")[:320]
    rel_path = path.relative_to(vault_path / "second-brain").with_suffix("").as_posix()
    return BacklogEffort(
        slug=_to_ascii(dir_name),
        title=title,
        area=_to_ascii(meta.get("area") or "unassigned"),
        priority=_to_ascii(meta.get("priority") or "unspecified"),
        updated_date=_to_ascii(meta.get("updated_date") or "unknown"),
        objective=objective,
        goal=goal,
        rel_link=rel_path,
    )


def load_backlog_efforts(vault_path: Path) -> list[BacklogEffort]:
    backlog_dir = vault_path / "second-brain" / "02-efforts" / "backlog"
    if not backlog_dir.is_dir():
        raise BacklogTriageError(f"Missing backlog directory: {backlog_dir}")
    efforts: list[BacklogEffort] = []
    for subdir in sorted(backlog_dir.iterdir()):
        if not subdir.is_dir():
            continue
        hubs = sorted(subdir.glob("_*.md"))
        if not hubs:
            continue
        efforts.append(_parse_backlog_effort(hubs[0], vault_path))
    return efforts


_JEV_SCHEMA: dict[str, Any] = {
    "questions": {
        "verdict": {
            "type": "choice",
            "instructions": "Classify backlog effort against active life-area goals into promote, keep, or prune_candidate",
            "criteria": {
                "promote": "High alignment with active area goals and clear near-term leverage",
                "keep": "Valid backlog effort to retain until capacity opens or dependencies clear",
                "prune_candidate": "Stale, superseded, or low alignment with area goals; flag for human review only",
            },
        },
        "aligned_with_areas": {
            "type": "noul",
            "instructions": "True if the effort objective directly supports one or more 01-areas goals",
        },
        "alignment_score": {
            "type": "score",
            "criteria": [
                "Unaligned or superseded effort with minimal area impact",
                "Weak or deferred alignment with area goals",
                "Moderate alignment supporting an ongoing area",
                "Direct high-leverage alignment with top-priority area goals",
            ],
        },
        "stale": {
            "type": "noul",
            "instructions": "True if the effort appears stale, blocked indefinitely, or low leverage relative to current area priorities",
        },
    }
}

_VERDICT_GUIDANCE: dict[str, str] = {
    "promote": "candidate for active promotion",
    "keep": "retain in backlog",
    "prune_candidate": "review manually for archival",
}


def build_jev_messages(effort: BacklogEffort, areas: Sequence[AreaGoal]) -> list[dict[str, str]]:
    area_lines = [f"- {a.slug} ({a.title}, priority {a.priority}): {a.summary}" for a in areas]
    effort_block = [
        f"Effort: {effort.title}",
        f"Area: {effort.area}",
        f"Priority: {effort.priority}",
        f"Updated: {effort.updated_date}",
        f"Objective: {effort.objective or 'none'}",
        f"Goal: {effort.goal or 'none'}",
    ]
    system_prompt = (
        "Score one backlog effort against the user's area MOC goals. "
        "Return strict JSON matching the schema keys.\n"
        f"```json\n{json.dumps(_JEV_SCHEMA)}\n```"
    )
    user_prompt = "Areas:\n" + "\n".join(area_lines) + "\n\nBacklog Effort:\n" + "\n".join(effort_block)
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]


def _extract_json_object(raw_content: str) -> dict[str, Any]:
    cleaned = raw_content.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned).strip()
    try:
        loaded = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise BacklogTriageError(f"Muninn Jev returned invalid JSON: {exc}") from exc
    if not isinstance(loaded, dict):
        raise BacklogTriageError("Muninn Jev response must be a JSON object")
    return loaded


def _parse_bool_flag(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() == "true"


def _parse_alignment_score(raw: Any, effort_slug: str) -> int:
    if raw is None or raw == "":
        raise BacklogTriageError(f"Missing alignment_score for effort {effort_slug}")
    try:
        score = int(round(float(str(raw).strip())))
    except ValueError as exc:
        raise BacklogTriageError(f"Invalid alignment_score {raw!r} for effort {effort_slug}") from exc
    return max(1, min(10, score))


def _format_age_fragment(updated_date: str, reference_date: date | None) -> str:
    if reference_date is None:
        return f"updated {updated_date}"
    try:
        updated = date.fromisoformat(updated_date)
    except ValueError:
        return f"updated {updated_date}"
    age_days = max(0, (reference_date - updated).days)
    return f"updated {age_days}d ago"


def _build_rationale(
    effort: BacklogEffort,
    verdict: str,
    aligned: bool,
    score: int,
    stale: bool,
    reference_date: date | None,
) -> str:
    align_label = "area-aligned" if aligned else "weak area match"
    freshness = "flagged stale" if stale else "fresh"
    age_note = _format_age_fragment(effort.updated_date, reference_date)
    guidance = _VERDICT_GUIDANCE[verdict]
    raw = (
        f"{align_label}, score {score}/10, {freshness}, "
        f"priority {effort.priority}, {age_note}; {guidance}."
    )
    return _to_ascii(raw)[:240]


def parse_triage_verdict(
    effort: BacklogEffort,
    raw_content: str,
    *,
    reference_date: date | None = None,
) -> TriageVerdict:
    parsed = _extract_json_object(raw_content)
    verdict = _to_ascii(str(parsed.get("verdict") or "")).lower()
    if verdict not in VALID_VERDICTS:
        raise BacklogTriageError(f"Invalid verdict {verdict!r} for effort {effort.slug}")
    aligned = _parse_bool_flag(parsed.get("aligned_with_areas", False))
    score = _parse_alignment_score(parsed.get("alignment_score"), effort.slug)
    stale = _parse_bool_flag(parsed.get("stale", False))
    rationale = _build_rationale(effort, verdict, aligned, score, stale, reference_date)
    return TriageVerdict(
        effort=effort,
        verdict=verdict,
        aligned_with_areas=aligned,
        alignment_score=score,
        stale=stale,
        rationale=rationale,
    )


def _extract_choice_content(body: dict[str, Any]) -> str:
    choices = body.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        raise BacklogTriageError("Muninn response returned empty choices")
    content = str((choices[0].get("message") or {}).get("content") or "").strip()
    if not content:
        raise BacklogTriageError("Muninn response returned empty message content")
    return content


def call_muninn_jev(
    base_url: str,
    api_key: str,
    messages: Sequence[dict[str, str]],
    *,
    model: str = DEFAULT_JEV_MODEL,
    timeout: float = 20.0,
    opener: Opener | None = None,
) -> str:
    clean_url = base_url.strip().rstrip("/")
    clean_key = api_key.strip()
    if not clean_url:
        raise ValueError("MUNINN_BASE_URL is required")
    if not clean_key:
        raise ValueError("MUNINN_MASTER_KEY is required")
    payload = {"model": model, "messages": list(messages), "temperature": 0.0}
    req = urllib.request.Request(
        f"{clean_url}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {clean_key}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    http_open = opener or urllib.request.urlopen
    try:
        with http_open(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise BacklogTriageError(f"Muninn HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise BacklogTriageError(f"Muninn request failed: {exc}") from exc
    return _extract_choice_content(body)


def _count_by_verdict(verdicts: Sequence[TriageVerdict]) -> dict[str, int]:
    counts = {label: 0 for label in VALID_VERDICTS}
    for item in verdicts:
        counts[item.verdict] += 1
    return counts


def _format_verdict_bullet(item: TriageVerdict) -> str:
    align_tag = "aligned" if item.aligned_with_areas else "weak-alignment"
    return (
        f"- [[{item.effort.rel_link}|{item.effort.title}]] "
        f"({item.effort.area}, priority: {item.effort.priority}, {align_tag}): "
        f"{item.rationale}"
    )


def _format_grouped_sections(verdicts: Sequence[TriageVerdict]) -> list[str]:
    grouped: dict[str, list[TriageVerdict]] = {label: [] for label in VALID_VERDICTS}
    for item in verdicts:
        grouped[item.verdict].append(item)
    lines: list[str] = []
    for key, heading in (
        ("promote", "Promote Candidates"),
        ("keep", "Keep"),
        ("prune_candidate", "Prune Candidates"),
    ):
        lines.extend(["", f"## {heading}", ""])
        bucket = grouped[key]
        lines.extend(_format_verdict_bullet(item) for item in bucket) if bucket else lines.append("- None")
    return lines


def render_review_markdown(
    month_label: str,
    generated_date: str,
    verdicts: Sequence[TriageVerdict],
    *,
    model: str = DEFAULT_JEV_MODEL,
) -> str:
    counts = _count_by_verdict(verdicts)
    lines = [
        "---",
        "type: review",
        "review_type: backlog-triage",
        f"period: {month_label}",
        f"generated_date: {generated_date}",
        f"model: {_to_ascii(model)}",
        "---",
        "",
        f"# Backlog Triage Review - {month_label}",
        "",
        "Read-only review: no backlog efforts were moved, archived, or deleted.",
        "",
        "## Summary",
        "",
        f"- Total scored: {len(verdicts)}",
        f"- Promote candidates: {counts['promote']}",
        f"- Keep: {counts['keep']}",
        f"- Prune candidates: {counts['prune_candidate']}",
    ]
    lines.extend(_format_grouped_sections(verdicts))
    return "\n".join(lines) + "\n"


def render_discord_summary(
    month_label: str,
    verdicts: Sequence[TriageVerdict],
    review_rel_path: str,
) -> str:
    counts = _count_by_verdict(verdicts)
    lines = [
        f"**Monthly Backlog Triage - {month_label}**",
        (
            f"Scored {len(verdicts)} efforts "
            f"(promote: {counts['promote']}, keep: {counts['keep']}, "
            f"prune_candidate: {counts['prune_candidate']})."
        ),
        "Read-only review: zero efforts moved, archived, or deleted.",
        f"Review note: `{review_rel_path}`",
    ]
    highlights = [v for v in verdicts if v.verdict in ("promote", "prune_candidate")]
    if highlights:
        lines.append("Highlights:")
        for item in highlights[:8]:
            lines.append(f"- [{item.verdict}] {item.effort.title}: {item.rationale}")
    return _sanitize_multiline_ascii("\n".join(lines))


def _sanitize_multiline_ascii(text: str) -> str:
    return "\n".join(_to_ascii(line) for line in text.splitlines())


def write_review_note(vault_path: Path, month_label: str, markdown: str) -> Path:
    review_dir = vault_path / REVIEW_REL_DIR
    review_dir.mkdir(parents=True, exist_ok=True)
    review_path = review_dir / f"{month_label}-Backlog-Triage.md"
    review_path.write_text(markdown, encoding="utf-8")
    return review_path


def _require_env(env: Mapping[str, str], name: str) -> str:
    value = (env.get(name) or "").strip()
    if not value:
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def _resolve_vault_path(env: Mapping[str, str]) -> Path:
    raw = (env.get("VAULT_PATH") or env.get("OBSIDIAN_VAULT_PATH") or "").strip()
    if raw:
        path = Path(raw)
    elif Path("/app/vault").is_dir():
        path = Path("/app/vault")
    elif Path("/opt/atlas/vault").is_dir():
        path = Path("/opt/atlas/vault")
    else:
        raise ValueError("VAULT_PATH is required and default vault paths do not exist")
    if not path.is_dir():
        raise BacklogTriageError(f"Vault path does not exist: {path}")
    return path


def _resolve_dates(target_month: str | None, now_utc: datetime | None) -> tuple[str, str]:
    instant = now_utc or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    local_dt = instant.astimezone(AUCKLAND_TZ)
    generated_date = local_dt.strftime("%Y-%m-%d")
    if target_month is None:
        return local_dt.strftime("%Y-%m"), generated_date
    clean = target_month.strip()
    if not re.fullmatch(r"\d{4}-\d{2}", clean):
        raise ValueError(f"target_month must be YYYY-MM, got {target_month!r}")
    return clean, generated_date


def _build_default_jev_caller(
    env: Mapping[str, str],
    *,
    model: str,
    opener: Opener | None,
) -> JevCaller:
    base_url = _require_env(env, "MUNINN_BASE_URL")
    api_key = _require_env(env, "MUNINN_MASTER_KEY")
    return lambda msgs: call_muninn_jev(base_url, api_key, msgs, model=model, opener=opener)


def _publish_review(
    vault_path: Path,
    month_label: str,
    markdown: str,
    verdicts: Sequence[TriageVerdict],
    review_rel_path: str,
    channel_id: str,
    client: DiscordClient,
) -> tuple[str, dict[str, object]]:
    written = write_review_note(vault_path, month_label, markdown)
    summary = render_discord_summary(month_label, verdicts, review_rel_path)
    discord_res = client.post_to_channel(channel_id, summary, title=f"Backlog Triage - {month_label}")
    return str(written), discord_res


def _resolve_discord_target(
    env: Mapping[str, str],
    discord_client: DiscordClient | None,
) -> tuple[str, DiscordClient]:
    channel_id = _require_env(env, "DISCORD_CHANNEL_INFO_ID")
    client = discord_client or DiscordClient(_require_env(env, "DISCORD_BOT_TOKEN"))
    return channel_id, client


def run_backlog_triage(
    env: Mapping[str, str],
    *,
    dry_run: bool = False,
    target_month: str | None = None,
    now_utc: datetime | None = None,
    discord_client: DiscordClient | None = None,
    jev_caller: JevCaller | None = None,
    opener: Opener | None = None,
) -> dict[str, object]:
    month_label, generated_date = _resolve_dates(target_month, now_utc)
    ref_date = date.fromisoformat(generated_date)
    model = (env.get("JEV_MODEL") or DEFAULT_JEV_MODEL).strip() or DEFAULT_JEV_MODEL
    caller = jev_caller or _build_default_jev_caller(env, model=model, opener=opener)
    discord_target = None if dry_run else _resolve_discord_target(env, discord_client)
    vault_path = _resolve_vault_path(env)
    areas = load_area_goals(vault_path)
    verdicts = [
        parse_triage_verdict(e, caller(build_jev_messages(e, areas)), reference_date=ref_date)
        for e in load_backlog_efforts(vault_path)
    ]
    markdown = render_review_markdown(month_label, generated_date, verdicts, model=model)
    review_rel_path = (REVIEW_REL_DIR / f"{month_label}-Backlog-Triage.md").as_posix()
    result: dict[str, object] = {
        "job": "backlog-triage",
        "period": month_label,
        "dry_run": dry_run,
        "total_efforts": len(verdicts),
        "counts": _count_by_verdict(verdicts),
        "review_path": review_rel_path,
        "markdown": markdown,
    }
    if discord_target is None:
        return result
    written_path, discord_res = _publish_review(
        vault_path, month_label, markdown, verdicts, review_rel_path, discord_target[0], discord_target[1]
    )
    result["written_path"] = written_path
    result["discord"] = discord_res
    return result
