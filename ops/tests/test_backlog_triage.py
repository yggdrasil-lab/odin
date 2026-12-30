"""Unit tests for the monthly read-only Jev backlog triage runner."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ops import backlog_triage_runner as btr
from ops import discord_client


class _FakeHttpResponse:
    def __init__(self, body: dict[str, object]) -> None:
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _seed_vault(root: Path) -> None:
    areas_dir = root / "second-brain" / "01-areas"
    areas_dir.mkdir(parents=True, exist_ok=True)
    (areas_dir / "00-health.md").write_text(
        "---\ntype: area-moc\narea: 00-health\npriority: 0\n---\n\n# 00-Health\n\nSustained energy and strength.\n",
        encoding="utf-8",
    )
    (areas_dir / "90-infrastructure.md").write_text(
        "---\ntype: area-moc\narea: 90-infrastructure\npriority: 90\n---\n\n# 90-Infrastructure\n\nReliable PR-first homelab.\n",
        encoding="utf-8",
    )

    backlog_dir = root / "second-brain" / "02-efforts" / "backlog"
    samples = {
        "Traefik v3 Migration": (
            "90-Infrastructure",
            "high",
            "Upgrade reverse proxy from v2 to v3.",
            "Zero-downtime Traefik v3 cutover.",
        ),
        "Family File Backup": (
            "90-Infrastructure",
            "medium",
            "Document encrypted offsite backups.",
            "Quarterly restore verification.",
        ),
        "Old Sale Wait": (
            "90-Infrastructure",
            "low",
            "Wait for Black Friday promo.",
            "Maybe renew if discounted.",
        ),
    }
    for name, (area, priority, obj, goal) in samples.items():
        effort_dir = backlog_dir / name
        effort_dir.mkdir(parents=True, exist_ok=True)
        (effort_dir / f"_{name}.md").write_text(
            (
                f"---\ntype: effort\nstatus: backlog\npriority: {priority}\n"
                f"area: {area}\nupdated_date: 2026-10-25\n---\n\n"
                f"# {name}\n\n## Objective\n\n{obj}\n\n## Goal\n\n{goal}\n"
            ),
            encoding="utf-8",
        )


def _load_jev_shim() -> object:
    shim_path = REPO_ROOT / "jev-shim" / "shim.py"
    spec = importlib.util.spec_from_file_location("jev_shim_under_test", shim_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _mock_muninn_opener(recorded: list[dict[str, object]]) -> btr.Opener:
    verdict_map = {
        "Traefik v3 Migration": ("promote", "true", "9", "false"),
        "Family File Backup": ("keep", "true", "7", "false"),
        "Old Sale Wait": ("prune_candidate", "false", "2", "true"),
    }

    def _open(req: object, timeout: float = 20.0) -> _FakeHttpResponse:
        payload = json.loads(req.data.decode("utf-8"))  # type: ignore[attr-defined]
        recorded.append(
            {
                "url": req.full_url,  # type: ignore[attr-defined]
                "auth": dict(req.header_items()).get("Authorization"),  # type: ignore[attr-defined]
                "payload": payload,
            }
        )
        user_text = payload["messages"][1]["content"]
        for name, (verdict, aligned, score, stale) in verdict_map.items():
            if f"Effort: {name}" in user_text:
                content = json.dumps(
                    {
                        "verdict": verdict,
                        "aligned_with_areas": aligned,
                        "alignment_score": score,
                        "stale": stale,
                    }
                )
                return _FakeHttpResponse({"choices": [{"message": {"content": content}}]})
        raise AssertionError(f"Unexpected effort prompt: {user_text}")

    return _open


class _FakeDiscord:
    def __init__(self) -> None:
        self.posts: list[tuple[str, str, str | None]] = []

    def post_to_channel(self, channel_id: str, content: str, *, title: str | None = None) -> dict[str, object]:
        self.posts.append((channel_id, content, title))
        return {"mode": "text", "message_ids": ["m1"], "chunk_count": 1}


class BacklogTriageTests(unittest.TestCase):
    def test_scores_all_backlog_efforts_writes_review_and_never_deletes(self) -> None:
        recorded: list[dict[str, object]] = []
        discord = _FakeDiscord()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            _seed_vault(root)
            before_files = sorted(
                p.relative_to(root).as_posix()
                for p in (root / "second-brain" / "02-efforts" / "backlog").rglob("*")
            )
            env = {
                "VAULT_PATH": tmpdir,
                "MUNINN_BASE_URL": "http://muninn:4000/v1",
                "MUNINN_MASTER_KEY": "secret-key",
                "DISCORD_CHANNEL_INFO_ID": "12345",
                "DISCORD_BOT_TOKEN": "bot-tok",
            }
            res = btr.run_backlog_triage(
                env,
                now_utc=datetime(2026, 12, 30, 1, 0, tzinfo=timezone.utc),
                discord_client=discord,  # type: ignore[arg-type]
                opener=_mock_muninn_opener(recorded),
            )
            after_files = sorted(
                p.relative_to(root).as_posix()
                for p in (root / "second-brain" / "02-efforts" / "backlog").rglob("*")
            )
            self.assertEqual(before_files, after_files)
            self.assertEqual(len(recorded), 3)
            self.assertEqual(recorded[0]["url"], "http://muninn:4000/v1/chat/completions")
            self.assertEqual(recorded[0]["auth"], "Bearer secret-key")
            self.assertEqual(recorded[0]["payload"]["model"], "jev-decision")
            self.assertEqual(res["counts"], {"promote": 1, "keep": 1, "prune_candidate": 1})

            review = root / "second-brain" / "03-journals" / "reviews" / "2026-12-Backlog-Triage.md"
            self.assertTrue(review.is_file())
            text = review.read_text(encoding="utf-8")
            self.assertTrue(text.isascii())
            self.assertNotIn("\u2014", text)
            self.assertNotIn("\u2013", text)
            self.assertIn("Traefik v3 Migration", text)
            self.assertIn("score 9/10", text)
            self.assertIn("updated 66d ago", text)
            self.assertIn("flagged stale", text)
            self.assertIn("Family File Backup", text)
            self.assertIn("Old Sale Wait", text)
            self.assertIn("no backlog efforts were moved, archived, or deleted", text)

            self.assertEqual(len(discord.posts), 1)
            self.assertEqual(discord.posts[0][0], "12345")
            self.assertTrue(discord.posts[0][1].isascii())

    def test_dry_run_skips_review_write_and_discord_post(self) -> None:
        recorded: list[dict[str, object]] = []
        discord = _FakeDiscord()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            _seed_vault(root)
            env = {
                "VAULT_PATH": tmpdir,
                "MUNINN_BASE_URL": "http://muninn:4000/v1",
                "MUNINN_MASTER_KEY": "secret-key",
            }
            res = btr.run_backlog_triage(
                env,
                dry_run=True,
                target_month="2026-12",
                discord_client=discord,  # type: ignore[arg-type]
                opener=_mock_muninn_opener(recorded),
            )
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["total_efforts"], 3)
            self.assertEqual(discord.posts, [])
            self.assertFalse((root / "second-brain" / "03-journals" / "reviews").exists())
            md = str(res["markdown"])
            self.assertTrue(md.isascii())
            self.assertIn("# Backlog Triage Review - 2026-12", md)

    def test_fails_loud_on_missing_credentials_and_http_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            _seed_vault(root)
            with self.assertRaisesRegex(ValueError, "MUNINN_BASE_URL"):
                btr.run_backlog_triage({"VAULT_PATH": tmpdir, "MUNINN_MASTER_KEY": "k"}, dry_run=True)
            with self.assertRaisesRegex(ValueError, "MUNINN_MASTER_KEY"):
                btr.run_backlog_triage(
                    {"VAULT_PATH": tmpdir, "MUNINN_BASE_URL": "http://muninn:4000/v1"},
                    dry_run=True,
                )

            def _http_500(req: object, timeout: float = 20.0) -> object:
                raise urllib.error.HTTPError(
                    "http://muninn:4000/v1/chat/completions",
                    500,
                    "Internal Server Error",
                    {},  # type: ignore[arg-type]
                    None,
                )

            with self.assertRaisesRegex(btr.BacklogTriageError, "HTTP 500"):
                btr.run_backlog_triage(
                    {
                        "VAULT_PATH": tmpdir,
                        "MUNINN_BASE_URL": "http://muninn:4000/v1",
                        "MUNINN_MASTER_KEY": "k",
                    },
                    dry_run=True,
                    opener=_http_500,
                )

    def test_fails_loud_on_missing_vault_dirs_and_invalid_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaisesRegex(btr.BacklogTriageError, "Missing areas directory"):
                btr.run_backlog_triage(
                    {
                        "VAULT_PATH": tmpdir,
                        "MUNINN_BASE_URL": "http://muninn:4000/v1",
                        "MUNINN_MASTER_KEY": "k",
                    },
                    dry_run=True,
                )

            root = Path(tmpdir)
            _seed_vault(root)
            with self.assertRaisesRegex(btr.BacklogTriageError, "Invalid verdict"):
                btr.run_backlog_triage(
                    {
                        "VAULT_PATH": tmpdir,
                        "MUNINN_BASE_URL": "http://muninn:4000/v1",
                        "MUNINN_MASTER_KEY": "k",
                    },
                    dry_run=True,
                    jev_caller=lambda _msgs: json.dumps({"verdict": "delete_now", "rationale": "bad"}),
                )

    def test_jev_schema_passes_jev_shim_validation(self) -> None:
        shim = _load_jev_shim()
        shim.validate_questions_schema(btr._JEV_SCHEMA["questions"])  # type: ignore[attr-defined]
        valid_types = shim.VALID_QUESTION_TYPES  # type: ignore[attr-defined]
        for key, spec in btr._JEV_SCHEMA["questions"].items():
            self.assertIn(spec["type"], valid_types, f"Invalid type for {key}")

    def test_non_dry_run_checks_discord_env_before_scoring(self) -> None:
        calls: list[int] = []
        with tempfile.TemporaryDirectory() as tmpdir:
            _seed_vault(Path(tmpdir))
            with self.assertRaisesRegex(ValueError, "DISCORD_CHANNEL_INFO_ID"):
                btr.run_backlog_triage(
                    {
                        "VAULT_PATH": tmpdir,
                        "MUNINN_BASE_URL": "http://muninn:4000/v1",
                        "MUNINN_MASTER_KEY": "k",
                        "DISCORD_BOT_TOKEN": "tok",
                    },
                    dry_run=False,
                    jev_caller=lambda _msgs: (calls.append(1) or "{}"),
                )
        self.assertEqual(calls, [])

    def test_module_and_output_have_zero_unicode_dashes(self) -> None:
        src = (REPO_ROOT / "ops" / "backlog_triage_runner.py").read_text(encoding="utf-8")
        self.assertNotIn("\u2014", src)
        self.assertNotIn("\u2013", src)
        self.assertTrue(discord_client.USER_AGENT.isascii())


if __name__ == "__main__":
    unittest.main()
