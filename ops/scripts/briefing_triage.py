#!/usr/bin/env python3
"""TypeSafe Jev System One Decision Triage for Daily Briefing & Swarm Standup.

Provides deterministic, sub-300ms decision gating for:
1. Standup Commit Materiality Filtering (Noul)
2. Operational Friction Tier Classification (Choice)
3. Subjective Decision Necessity Gating (Noul)
"""

# ============================================================================
# 1. IMPORTS & CONSTANTS
# ============================================================================
import argparse
from dataclasses import asdict, dataclass
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Callable, Sequence
import urllib.request

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] [briefing-triage] %(message)s",
)
logger = logging.getLogger("briefing-triage")

USER_AGENT = "Yggdrasil-DailyBriefing/1.0 (HermesAgent)"
DEFAULT_MODEL = os.environ.get("JEV_MODEL", "jev-decision")


# ============================================================================
# 2. DOMAIN MODELS (Pure Data - Zero I/O)
# ============================================================================
@dataclass(frozen=True)
class CommitEvaluation:
    commit: str
    material: bool
    latency_seconds: float
    verdict: str


@dataclass(frozen=True)
class FrictionTriageResult:
    tier: str
    create_thread: bool
    raw_verdict: str
    latency_seconds: float


@dataclass(frozen=True)
class DecisionGateResult:
    create_thread: bool
    tier: str
    raw_verdict: str
    latency_seconds: float


# ============================================================================
# 3. GATEWAY / ADAPTER (Muninn LiteLLM HTTP & Git Discovery)
# ============================================================================
class MuninnJevGateway:
    """Executes bounded HTTP calls against Muninn LiteLLM router and discovers Forge commits."""

    def resolve_endpoint(self) -> str:
        if os.environ.get("MUNINN_BASE_URL"):
            return os.environ["MUNINN_BASE_URL"].rstrip("/") + "/chat/completions"
        if os.path.exists("/.dockerenv") or os.environ.get("CONTAINER"):
            return "http://muninn:4000/v1/chat/completions"
        return "https://muninn.tienzo.net/v1/chat/completions"

    def resolve_api_key(self) -> str:
        for env_var in (
            "MUNINN_MASTER_KEY",
            "MUNINN_API_KEY",
            "LITELLM_MASTER_KEY",
            "OPENAI_API_KEY",
        ):
            if os.environ.get(env_var):
                return os.environ[env_var]
        return ""

    def call_jev(
        self,
        prompt_system: str,
        user_content: str,
        model: str = DEFAULT_MODEL,
        timeout: float = 8.0,
    ) -> tuple[str, float]:
        endpoint = self.resolve_endpoint()
        api_key = self.resolve_api_key()
        if not api_key:
            logger.warning("MUNINN_MASTER_KEY not found in environment; failing open.")
            return "fallback_error", 0.0

        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": prompt_system},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0.0,
        }
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
            method="POST",
        )
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                elapsed = time.time() - t0
                body = json.loads(resp.read().decode("utf-8"))
                content = body["choices"][0]["message"]["content"].strip()
                return content, elapsed
        except Exception as exc:
            logger.warning("Jev invocation failed (%s); failing open.", exc)
            return "fallback_error", 0.0

    def scan_repo_commits(self, repo_path: str) -> list[str]:
        try:
            out = subprocess.check_output(
                ["git", "--no-pager", "-C", repo_path, "log", "--since=24.hours.ago", "--oneline", "--no-merges"],
                text=True,
                timeout=5,
            )
            return [line.strip() for line in out.splitlines() if line.strip()]
        except Exception as exc:
            logger.error("Git log inspection failed: %s", exc)
            return []

    def scan_all_forge_commits(self) -> list[str]:
        vault_default = "/opt/atlas/vault" if Path("/opt/atlas/vault").exists() else "/app/vault"
        vault_root = Path(os.environ.get("VAULT_PATH") or os.environ.get("VAULT", vault_default))
        if not vault_root.is_dir():
            vault_root = Path("/app/vault")

        commit_lines: list[str] = []
        forge_dir = vault_root / "Forge"
        if forge_dir.is_dir():
            for repo in sorted(forge_dir.iterdir()):
                if repo.is_dir() and (repo / ".git").exists():
                    for line in self.scan_repo_commits(str(repo)):
                        commit_lines.append(f"[{repo.name}] {line}")
        return commit_lines


# ============================================================================
# 4. PURE BUSINESS LOGIC & TRIAGE EVALUATORS (Zero Subprocess, Zero Print)
# ============================================================================
def parse_batch_commit_verdicts(
    chunk: Sequence[str],
    verdict: str,
    latency: float,
) -> list[CommitEvaluation]:
    parsed_verdicts: dict[str, Any] = {}
    if verdict != "fallback_error":
        try:
            loaded = json.loads(verdict)
            if isinstance(loaded, dict):
                parsed_verdicts = loaded
        except Exception:
            if len(chunk) == 1:
                parsed_verdicts = {"c_0": "true" if "true" in verdict.lower() else "false"}

    per_item_latency = round(latency / max(len(chunk), 1), 3)
    evaluations: list[CommitEvaluation] = []
    for idx, commit_line in enumerate(chunk):
        key = f"c_{idx}"
        raw_val = str(parsed_verdicts.get(key, "true")).lower()
        is_material = raw_val == "true" or verdict == "fallback_error"
        evaluations.append(
            CommitEvaluation(
                commit=commit_line,
                material=is_material,
                latency_seconds=per_item_latency,
                verdict=raw_val,
            )
        )
    return evaluations


def filter_commit_materiality(
    commits: Sequence[str],
    batch_size: int = 10,
    gateway: MuninnJevGateway | None = None,
) -> list[ dict[str, Any]]:
    gw = gateway or MuninnJevGateway()
    cleaned = [c.strip() for c in commits if c and c.strip()]
    if not cleaned:
        return []

    instruction = (
        "True if this commit is a material engineering deliverable, feature, architectural upgrade, "
        "or significant fix suitable for an executive daily standup summary; False if routine chore, "
        "typo fix, automated sync, dependency lock churn, or minor formatting."
    )
    results: list[dict[str, Any]] = []

    for start_idx in range(0, len(cleaned), batch_size):
        chunk = cleaned[start_idx : start_idx + batch_size]
        questions: dict[str, Any] = {}
        state_lines: list[str] = []
        for idx, commit_line in enumerate(chunk):
            key = f"c_{idx}"
            questions[key] = {
                "type": "noul",
                "instructions": f"Evaluate commit {key} ('{commit_line[:80]}'): {instruction}",
            }
            state_lines.append(f"{key}: {commit_line}")

        schema = {"questions": questions}
        sys_prompt = f"Evaluate standup materiality for each commit:\n```json\n{json.dumps(schema)}\n```"
        verdict, latency = gw.call_jev(sys_prompt, "\n".join(state_lines), timeout=12.0)
        for ev in parse_batch_commit_verdicts(chunk, verdict, latency):
            results.append(asdict(ev))

    return results


def parse_friction_verdict(verdict: str, latency: float) -> FrictionTriageResult:
    tier = "tier_2_decision"
    create_thread = True
    try:
        parsed = json.loads(verdict)
        if isinstance(parsed, dict):
            if parsed.get("tier") in ("tier_1_autonomous", "tier_2_decision", "transient_noise"):
                tier = str(parsed["tier"])
            create_thread = str(parsed.get("create_thread", "false")).lower() == "true"
    except Exception:
        v_low = verdict.lower()
        if "tier_1_autonomous" in v_low:
            tier = "tier_1_autonomous"
            create_thread = False
        elif "transient_noise" in v_low:
            tier = "transient_noise"
            create_thread = False

    return FrictionTriageResult(
        tier=tier,
        create_thread=create_thread,
        raw_verdict=verdict,
        latency_seconds=round(latency, 3),
    )


def classify_friction_tier(
    friction_text: str,
    gateway: MuninnJevGateway | None = None,
) -> dict[str, Any]:
    gw = gateway or MuninnJevGateway()
    schema = {
        "questions": {
            "tier": {
                "type": "choice",
                "instructions": "Classify operational friction into tier_1_autonomous, tier_2_decision, or transient_noise",
                "criteria": {
                    "tier_1_autonomous": "Small, low-risk deterministic fix like timeout adjustment, regex fix, cache cleanup, or missing CLI flag",
                    "tier_2_decision": "Structural change, architectural trade-off, stack redeployment, or design choice requiring human approval",
                    "transient_noise": "Transient network blip or routine container restart during rolling deploy, safe to ignore",
                },
            },
            "create_thread": {
                "type": "noul",
                "instructions": "True if this friction requires a human decision in the Daily Briefing Decisions Queue today; False if autonomous or noise",
            },
        }
    }
    sys_prompt = f"Classify operational friction and decision gate:\n```json\n{json.dumps(schema)}\n```"
    verdict, latency = gw.call_jev(sys_prompt, f"Operational Friction:\n{friction_text}")
    return asdict(parse_friction_verdict(verdict, latency))


def parse_decision_gate_verdict(verdict: str, latency: float) -> DecisionGateResult:
    create_thread = True
    tier = "tier_2_decision"
    try:
        parsed = json.loads(verdict)
        if isinstance(parsed, dict):
            create_thread = str(parsed.get("create_thread", "true")).lower() == "true"
            if parsed.get("tier") in ("tier_1_autonomous", "tier_2_decision", "transient_noise"):
                tier = str(parsed["tier"])
    except Exception:
        create_thread = "true" in verdict.lower() or verdict == "fallback_error"

    return DecisionGateResult(
        create_thread=create_thread,
        tier=tier,
        raw_verdict=verdict,
        latency_seconds=round(latency, 3),
    )


def gate_decision_necessity(
    topic: str,
    context: str = "",
    gateway: MuninnJevGateway | None = None,
) -> dict[str, Any]:
    gw = gateway or MuninnJevGateway()
    schema = {
        "questions": {
            "create_thread": {
                "type": "noul",
                "instructions": (
                    "True if this operational issue, unverified memory, or proposal genuinely requires "
                    "Raymund's human cognitive attention and explicit approval in a public Discord thread today; "
                    "False if the agent can safely apply established standards, ignore transient noise, or resolve autonomously."
                ),
            },
            "tier": {
                "type": "choice",
                "instructions": "Classify item tier into tier_1_autonomous, tier_2_decision, or transient_noise",
                "criteria": {
                    "tier_1_autonomous": "Can be handled autonomously under existing rules",
                    "tier_2_decision": "Requires human architectural sign-off",
                    "transient_noise": "Non-actionable observation or noise",
                },
            },
        }
    }
    sys_prompt = f"Evaluate decision thread necessity and tier:\n```json\n{json.dumps(schema)}\n```"
    user_text = f"Topic: {topic}\nContext: {context}" if context else f"Topic: {topic}"
    verdict, latency = gw.call_jev(sys_prompt, user_text)
    return asdict(parse_decision_gate_verdict(verdict, latency))


def synthesize_standup_commits(
    commits: Sequence[str],
    gateway: MuninnJevGateway | None = None,
) -> str | None:
    if not commits:
        return None
    gw = gateway or MuninnJevGateway()
    sys_prompt = (
        "You are an executive engineering standup synthesizer. Summarize the following material git "
        "commits into at most 3 high-signal bullet points grouped by stack/domain. "
        "Keep it crisp, factual, and use standard ASCII hyphens only (no em/en dashes)."
    )
    user_content = "\n".join(f"- {c}" for c in list(commits)[:30])
    content, _ = gw.call_jev(sys_prompt, user_content, model="app-synthesize", timeout=25.0)
    return None if (content == "fallback_error" or not content) else content


# ============================================================================
# 5. PRESENTATION & CLI ENTRYPOINT
# ============================================================================
def cmd_filter_commits(gateway: MuninnJevGateway, args: argparse.Namespace) -> int:
    commit_lines: list[str] = []
    if args.input:
        with open(args.input, "r", encoding="utf-8") as f:
            commit_lines = [line.strip() for line in f if line.strip()]
    elif args.repo:
        commit_lines = gateway.scan_repo_commits(args.repo)
    else:
        if not sys.stdin.isatty():
            commit_lines = [line.strip() for line in sys.stdin if line.strip()]
        if not commit_lines:
            commit_lines = gateway.scan_all_forge_commits()

    evaluated = filter_commit_materiality(commit_lines, gateway=gateway)
    passing = [item for item in evaluated if item["material"]]
    material_list = [item["commit"] for item in passing]
    out_payload: dict[str, Any] = {
        "total_evaluated": len(evaluated),
        "material_count": len(passing),
        "material_commits": material_list,
        "details": evaluated,
    }
    if args.synthesize and material_list:
        synthesis = synthesize_standup_commits(material_list, gateway=gateway)
        if synthesis:
            out_payload["standup_synthesis"] = synthesis
    print(json.dumps(out_payload, indent=2))
    return 0


def cmd_classify_friction(gateway: MuninnJevGateway, args: argparse.Namespace) -> int:
    res = classify_friction_tier(args.text, gateway=gateway)
    print(json.dumps(res, indent=2))
    return 0


def cmd_gate_decision(gateway: MuninnJevGateway, args: argparse.Namespace) -> int:
    res = gate_decision_necessity(args.topic, args.context, gateway=gateway)
    print(json.dumps(res, indent=2))
    return 0


COMMAND_HANDLERS: dict[str, Callable[[MuninnJevGateway, argparse.Namespace], int]] = {
    "filter-commits": cmd_filter_commits,
    "classify-friction": cmd_classify_friction,
    "gate-decision": cmd_gate_decision,
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="TypeSafe Jev Triage for Daily Briefing")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_commits = subparsers.add_parser(
        "filter-commits", help="Filter git commits by standup materiality"
    )
    p_commits.add_argument("--input", "-i", help="Path to file containing commit lines")
    p_commits.add_argument("--repo", "-r", help="Git repo path to scan commits from past 24 hours")
    p_commits.add_argument(
        "--synthesize",
        action="store_true",
        help="Pre-synthesize standup summary via Muninn app-synthesize",
    )

    p_friction = subparsers.add_parser(
        "classify-friction", help="Classify operational friction into Tier 1 / Tier 2 / Noise"
    )
    p_friction.add_argument("--text", "-t", required=True, help="Error or friction description")

    p_decision = subparsers.add_parser(
        "gate-decision", help="Evaluate if item requires human decision attention"
    )
    p_decision.add_argument("--topic", required=True, help="Proposed decision topic")
    p_decision.add_argument("--context", default="", help="Additional background context")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    gateway = MuninnJevGateway()
    return COMMAND_HANDLERS[args.command](gateway, args)


if __name__ == "__main__":
    raise SystemExit(main())
