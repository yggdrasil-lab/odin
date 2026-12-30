"""Unit tests for the standalone odin_ops scheduled job runner."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ops import briefing_runner, discord_client, host_telemetry, run_job, topic_watch_runner
from ops.scripts import morning_copilot_aggregator as mca


def _sample_telemetry_payload(*, status_block: object = "default") -> dict[str, object]:
    if status_block == "default":
        status_block = {
            "IPAM": {
                "Subnets": {
                    "10.0.1.0/24": {
                        "IPsInUse": 30,
                        "DynamicIPsAvailable": 220,
                    }
                }
            }
        }
    return {
        "collected_at": "2026-12-23T06:15:00+13:00",
        "docker_services": [
            {"name": "odin_ops", "replicas": "1/1", "image": "odin-ops:odin"},
            {"name": "plutus_api", "replicas": "0/1", "image": "plutus-api:plutus"},
        ],
        "aether_net_inspect": [
            {
                "Name": "aether-net",
                "Status": status_block,
                "Peers": [{"IP": "10.0.0.1"}],
                "Services": {
                    "odin_ops": {"VIP": "10.0.1.5", "Tasks": [{"EndpointIP": "10.0.1.6"}]}
                },
                "Containers": {
                    "c1": {"IPv4Address": "10.0.1.7/24"},
                },
            }
        ],
        "disk_usage": [
            {
                "mount": "/",
                "total_bytes": 100 * 1024**3,
                "used_bytes": 40 * 1024**3,
                "free_bytes": 60 * 1024**3,
                "percent_used": 40.0,
            }
        ],
        "forge_commits_24h": [
            {
                "repo": "odin",
                "sha": "abc1234567890",
                "subject": "feat(ops): add standalone runner",
                "author_date": "2026-12-23T05:00:00+13:00",
            }
        ],
    }


class _FakeHttpResponse:
    def __init__(self, body: dict[str, object]) -> None:
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _FakeDiscordOpener:
    def __init__(self, channel_type: int = 0) -> None:
        self.channel_type = channel_type
        self.calls: list[tuple[str, str, dict[str, str], dict[str, object] | None]] = []

    def __call__(self, req: object, timeout: float = 15.0) -> _FakeHttpResponse:
        method = req.get_method()  # type: ignore[attr-defined]
        url = req.full_url  # type: ignore[attr-defined]
        headers = dict(req.header_items())  # type: ignore[attr-defined]
        body = json.loads(req.data.decode("utf-8")) if req.data else None  # type: ignore[attr-defined]
        self.calls.append((method, url, headers, body))
        if method == "GET" and "/channels/" in url:
            return _FakeHttpResponse({"id": "chan-1", "type": self.channel_type})
        if url.endswith("/threads"):
            return _FakeHttpResponse({"id": "thread-42"})
        if url.endswith("/users/@me/channels"):
            return _FakeHttpResponse({"id": "dm-99"})
        return _FakeHttpResponse({"id": f"msg-{len(self.calls)}"})


class HostTelemetryTests(unittest.TestCase):
    def test_parses_docker_154_ipam_and_degraded_service(self) -> None:
        snap = host_telemetry.parse_host_telemetry(json.dumps(_sample_telemetry_payload()))
        self.assertEqual(snap.healthy_count, 1)
        self.assertEqual(len(snap.degraded_services), 1)
        self.assertEqual(snap.degraded_services[0].name, "plutus_api")
        self.assertEqual(snap.ipam.subnet, "10.0.1.0/24")
        self.assertEqual(snap.ipam.ips_in_use, 30)
        self.assertEqual(snap.ipam.dynamic_ips_available, 220)
        self.assertEqual(snap.ipam.real_active_ips, 3)
        self.assertEqual(snap.ipam.phantom_leaked_ips, 24)
        self.assertEqual(snap.ipam.status, "PASS")

    def test_status_none_returns_ipam_error(self) -> None:
        snap = host_telemetry.parse_host_telemetry(
            json.dumps(_sample_telemetry_payload(status_block=None))
        )
        self.assertEqual(snap.ipam.status, "ERROR")
        self.assertTrue(snap.ipam.degraded)
        self.assertIn("Status.IPAM.Subnets", snap.ipam.reason)

    def test_malformed_or_missing_keys_fail_loud(self) -> None:
        with self.assertRaises(ValueError):
            host_telemetry.parse_host_telemetry("{bad json")
        with self.assertRaises(ValueError):
            host_telemetry.parse_host_telemetry(json.dumps({"collected_at": "2026-12-23"}))


class DiscordClientTests(unittest.TestCase):
    def test_empty_token_raises(self) -> None:
        with self.assertRaises(ValueError):
            discord_client.DiscordClient("")

    def test_forum_channel_creates_thread_and_chunks_followups(self) -> None:
        opener = _FakeDiscordOpener(channel_type=15)
        client = discord_client.DiscordClient("fake-token", opener=opener)
        long_text = "\n".join(f"Line {i}: " + ("x" * 120) for i in range(25))
        res = client.post_to_channel("123", long_text, title="AI Watch Digest")
        self.assertEqual(res["mode"], "forum")
        self.assertEqual(res["thread_id"], "thread-42")
        self.assertGreater(res["chunk_count"], 1)
        self.assertEqual(opener.calls[1][0], "POST")
        self.assertTrue(opener.calls[1][1].endswith("/channels/123/threads"))
        self.assertEqual(opener.calls[2][1].split("/api/v10")[1], "/channels/thread-42/messages")
        self.assertEqual(opener.calls[1][2].get("User-agent"), discord_client.USER_AGENT)

    def test_send_failure_dm_opens_dm_and_posts(self) -> None:
        opener = _FakeDiscordOpener(channel_type=0)
        client = discord_client.DiscordClient("fake-token", opener=opener)
        res = client.send_failure_dm("999", "daily-briefing", "boom")
        self.assertEqual(res["dm_channel_id"], "dm-99")
        self.assertTrue(opener.calls[0][1].endswith("/users/@me/channels"))
        self.assertTrue(opener.calls[1][1].endswith("/channels/dm-99/messages"))


class BriefingRunnerTests(unittest.TestCase):
    def test_executive_briefing_persists_journal_and_posts(self) -> None:
        snap = host_telemetry.parse_host_telemetry(json.dumps(_sample_telemetry_payload()))
        opener = _FakeDiscordOpener(channel_type=0)
        client = discord_client.DiscordClient("tok", opener=opener)
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {"VAULT_PATH": tmpdir, "DISCORD_CHANNEL_INFO_ID": "111", "DISCORD_BOT_TOKEN": "tok"}
            res = briefing_runner.run_executive_briefing(
                env,
                snap,
                target_date="2026-12-23",
                discord_client=client,
                plutus_fetcher=lambda _u, d: mca.PlutusTelemetry(as_of_date=d, runway_weeks=24.5),
                chronos_fetcher=lambda _u, d: mca.ChronosSummary(date=d, available=True),
                odysseus_fetcher=lambda _d, _u, _t: mca.OdysseusTravelDigest(status="none"),
            )
            journal = Path(tmpdir) / "second-brain" / "03-journals" / "daily" / "2026" / "12" / "2026-12-23.md"
            self.assertTrue(journal.is_file())
            self.assertIn("Host Disk Usage", journal.read_text(encoding="utf-8"))
            self.assertIn("plutus_api", res["markdown"])
            self.assertEqual(res["discord"]["mode"], "text")

    def test_daily_briefing_missing_biometrics_stays_honest(self) -> None:
        snap = host_telemetry.parse_host_telemetry(json.dumps(_sample_telemetry_payload()))
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {"VAULT_PATH": tmpdir}
            res = briefing_runner.run_daily_briefing(
                env,
                snap,
                dry_run=True,
                target_date="2026-12-23",
                eir_fetcher=lambda _u, d: mca.EirTelemetry(date=d, recovery_tier="unpopulated"),
                kratos_fetcher=lambda _u, d, _t: mca.KratosTelemetry(date=d, iso_week="2026-W52", today_activity="Upper A"),
                commit_triager=lambda lines: (list(lines), "- odin: added standalone runner"),
            )
            self.assertFalse(res["biometrics_populated"])
            self.assertIn("Biometrics pending", res["markdown"])
            self.assertNotIn("Green", res["markdown"])
            self.assertIn("# 🌅 Daily Briefing - 2026-12-23", res["markdown"])
            self.assertIn("Upper A", res["markdown"])
            self.assertIn("added standalone runner", res["markdown"])
            journal = Path(tmpdir) / "second-brain" / "03-journals" / "daily" / "2026" / "12" / "2026-12-23.md"
            self.assertFalse(journal.exists())


def _sample_report(target_date: str = "2026-12-29") -> mca.MorningCopilotReport:
    return mca.MorningCopilotReport(
        date=target_date,
        eir=mca.EirTelemetry(date=target_date, recovery_tier="unpopulated"),
        kratos=mca.KratosTelemetry(date=target_date, iso_week="2026-W53", today_activity="Upper A"),
        plutus=mca.PlutusTelemetry(as_of_date=target_date, runway_weeks=24.5),
        odin=mca.OdinTelemetry(),
        chronos=mca.ChronosSummary(date=target_date, available=True),
    )


class JournalFormattingTests(unittest.TestCase):
    def test_generate_executive_markdown_uses_h2_headings(self) -> None:
        report = _sample_report("2026-12-29")
        for section, expected_h2 in (
            ("all", "## 🌅 Morning Executive Copilot - 2026-12-29"),
            ("executive", "## 🌅 Morning Executive Copilot - 2026-12-29"),
            ("training", "## 🏋️ Biological Recovery & Training Directive - 2026-12-29"),
        ):
            md = mca.generate_executive_markdown(report, section=section)
            self.assertTrue(md.startswith(expected_h2), f"section={section}: {md.splitlines()[0]}")
            h1_lines = [line for line in md.splitlines() if line.startswith("# ")]
            self.assertEqual(h1_lines, [], f"unexpected H1 lines in section={section}: {h1_lines}")

    def test_append_to_obsidian_journal_creates_frontmatter_and_single_h1(self) -> None:
        report = _sample_report("2026-12-29")
        md = mca.generate_executive_markdown(report, section="executive")
        with tempfile.TemporaryDirectory() as tmpdir:
            ok = mca.append_to_obsidian_journal(tmpdir, "2026-12-29", md)
            self.assertTrue(ok)
            journal = Path(tmpdir) / "second-brain" / "03-journals" / "daily" / "2026" / "12" / "2026-12-29.md"
            text = journal.read_text(encoding="utf-8")
            expected_prefix = (
                "---\n"
                "date: 2026-12-29\n"
                "tags: [journal, briefing]\n"
                'location: "Auckland"\n'
                "---\n\n"
                "# 2026-12-29\n\n"
                "## 🌅 Morning Executive Copilot - 2026-12-29\n"
            )
            self.assertTrue(text.startswith(expected_prefix), f"unexpected prefix:\n{text[:240]}")
            h1_lines = [line for line in text.splitlines() if line.startswith("# ")]
            self.assertEqual(h1_lines, ["# 2026-12-29"])

    def test_append_to_obsidian_journal_existing_file_preserves_header(self) -> None:
        report = _sample_report("2026-12-29")
        md = mca.generate_executive_markdown(report, section="executive")
        with tempfile.TemporaryDirectory() as tmpdir:
            journal_dir = Path(tmpdir) / "second-brain" / "03-journals" / "daily" / "2026" / "12"
            journal_dir.mkdir(parents=True, exist_ok=True)
            journal = journal_dir / "2026-12-29.md"
            journal.write_text(
                "---\ndate: 2026-12-29\ntags: [journal]\n---\n\n# 2026-12-29\n\nExisting entry.\n",
                encoding="utf-8",
            )
            ok = mca.append_to_obsidian_journal(tmpdir, "2026-12-29", md)
            self.assertTrue(ok)
            text = journal.read_text(encoding="utf-8")
            self.assertEqual(text.count("---"), 2)
            self.assertNotIn("tags: [journal, briefing]", text)
            self.assertNotIn('location: "Auckland"', text)
            self.assertEqual([line for line in text.splitlines() if line.startswith("# ")], ["# 2026-12-29"])
            self.assertIn("Existing entry.", text)
            self.assertIn("## 🌅 Morning Executive Copilot - 2026-12-29", text)


class TopicWatchRunnerTests(unittest.TestCase):
    def test_watchlist_paths_use_04_references_taxonomy(self) -> None:
        expected = (
            "second-brain/04-references/systems/Infrastructure & Homelab Watchlist.md",
            "second-brain/04-references/systems/Artificial Intelligence Watchlist.md",
            "second-brain/04-references/concepts/Software Engineering Watchlist.md",
            "second-brain/04-references/concepts/Wealth & Finance Watchlist.md",
            "second-brain/04-references/concepts/Health & Fitness Watchlist.md",
        )
        self.assertEqual(topic_watch_runner.WATCHLIST_RELATIVE_PATHS, expected)

    def _write_watchlists(self, root: Path) -> None:
        for rel in topic_watch_runner.WATCHLIST_RELATIVE_PATHS:
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# Watchlist\n\n## 3. Materiality Filter\nBreaking changes.\n", encoding="utf-8")

    def test_orchestrates_five_watchlists_skip_and_commit_after_delivery(self) -> None:
        committed: list[str] = []
        posted: list[str] = []

        class _MockDiscord:
            def post_to_channel(self, channel_id: str, content: str, *, title: str | None = None) -> dict[str, object]:
                posted.append(title or "")
                return {"mode": "forum", "thread_id": "t-1", "chunk_count": 1}

        def _fake_runner(cmd: list[str], stdin_text: str | None) -> str:
            if "--commit-pending" in cmd:
                committed.append(cmd[cmd.index("--slug") + 1])
                return "Committed"
            if "--sweep" in cmd:
                wl = Path(cmd[cmd.index("--path") + 1]).stem
                if "Infrastructure" in wl:
                    return json.dumps({"slug": "infra", "title": "Infra Watch", "items": [], "pending_cursors": {}})
                if "Artificial Intelligence" in wl:
                    return json.dumps({
                        "slug": "ai_watch",
                        "title": "AI Watch",
                        "items": [{"title": "Release 1.0", "snippet": "Major"}],
                        "pending_cursors": {"org/repo": {"last_tag": "v1.0"}},
                    })
                return json.dumps({
                    "slug": wl.lower().replace(" ", "_"),
                    "title": wl,
                    "items": [{"title": "Noise", "snippet": "Minor"}],
                    "pending_cursors": {"other/repo": {"last_tag": "v0.1"}},
                })
            if "--mode" in cmd:
                payload = json.loads(stdin_text or "[]")
                if payload and payload[0]["title"] == "Release 1.0":
                    return json.dumps({"count": 1, "items": payload, "synthesis": "- Major v1.0 release"})
                return json.dumps({"count": 0, "items": []})
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            self._write_watchlists(root)
            env = {
                "VAULT_PATH": tmpdir,
                "OPS_STATE_DIR": str(root / "ops"),
                "DISCORD_CHANNEL_WATCH_ID": "555",
            }
            res = topic_watch_runner.run_topic_watch(
                env,
                discord_client=_MockDiscord(),  # type: ignore[arg-type]
                runner=_fake_runner,  # type: ignore[arg-type]
                target_date="2026-12-23",
            )
            self.assertEqual(len(res["results"]), 5)
            self.assertEqual(posted, ["AI Watch - 2026-12-23"])
            self.assertEqual(committed, ["ai_watch"])

    def test_discord_failure_leaves_cursors_uncommitted(self) -> None:
        committed: list[str] = []

        class _FailingDiscord:
            def post_to_channel(self, channel_id: str, content: str, *, title: str | None = None) -> dict[str, object]:
                raise discord_client.DiscordError("HTTP 500")

        def _fake_runner(cmd: list[str], stdin_text: str | None) -> str:
            if "--commit-pending" in cmd:
                committed.append(cmd[cmd.index("--slug") + 1])
                return "Committed"
            if "--sweep" in cmd:
                return json.dumps({
                    "slug": "slug_x",
                    "title": "Watch X",
                    "items": [{"title": "Release", "snippet": "Major"}],
                    "pending_cursors": {"org/repo": {"last_tag": "v2.0"}},
                })
            return json.dumps({"count": 1, "items": [{"title": "Release"}], "synthesis": "- v2.0"})

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            self._write_watchlists(root)
            env = {"VAULT_PATH": tmpdir, "OPS_STATE_DIR": str(root / "ops"), "DISCORD_CHANNEL_WATCH_ID": "555"}
            with self.assertRaises(RuntimeError):
                topic_watch_runner.run_topic_watch(
                    env,
                    discord_client=_FailingDiscord(),  # type: ignore[arg-type]
                    runner=_fake_runner,  # type: ignore[arg-type]
                    target_date="2026-12-23",
                )
            self.assertEqual(committed, [])


class RunJobAndComposeInvariantTests(unittest.TestCase):
    def test_cli_failure_sends_dm_and_exits_one(self) -> None:
        alerts: list[tuple[str, str, str]] = []
        env = {
            "DISCORD_BOT_TOKEN": "tok",
            "DISCORD_CHANNEL_INFO_ID": "111",
            "DISCORD_USER_ID": "999",
        }
        with patch("sys.stdin", io.StringIO("{invalid")):
            rc = run_job.main(
                ["executive-briefing", "--host-telemetry-stdin"],
                env=env,
                dm_sender=lambda tok, uid, job, err: alerts.append((uid, job, err)),
            )
        self.assertEqual(rc, 1)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0][0], "999")
        self.assertEqual(alerts[0][1], "executive-briefing")

    def test_backlog_triage_cli_dispatch_and_env_validation(self) -> None:
        with patch("ops.run_job.run_backlog_triage", return_value={"job": "backlog-triage", "markdown": "# ok"}) as mock_run:
            rc = run_job.main(
                ["backlog-triage", "--dry-run"],
                env={},
            )
        self.assertEqual(rc, 0)
        mock_run.assert_called_once_with({}, dry_run=True)

        alerts: list[tuple[str, str, str]] = []
        rc_missing = run_job.main(
            ["backlog-triage"],
            env={"DISCORD_BOT_TOKEN": "tok", "DISCORD_CHANNEL_INFO_ID": "111", "DISCORD_USER_ID": "999"},
            dm_sender=lambda _t, uid, job, err: alerts.append((uid, job, err)),
        )
        self.assertEqual(rc_missing, 1)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0][1], "backlog-triage")
        self.assertIn("MUNINN_BASE_URL", alerts[0][2])

    def test_compose_deploy_and_zero_dashes_invariants(self) -> None:
        compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertNotIn("docker.sock", compose)
        self.assertNotIn("hermes-agent", compose)
        self.assertNotIn("huginn-gateway", compose)
        self.assertNotIn("huginn-dashboard", compose)
        self.assertNotIn("mnemosyne", compose)
        self.assertNotIn("docker-socket-proxy", compose)
        self.assertNotIn("hermes_ssh_key", compose)

        ops_block = compose.split("  ops:\n", 1)[1].split("\n  qmd:\n", 1)[0]
        self.assertNotIn(":-", ops_block)
        self.assertIn('user: "1000:1000"', ops_block)
        self.assertIn('command: ["sleep", "infinity"]', ops_block)
        self.assertIn("aether-net", ops_block)
        self.assertIn("internal", ops_block)
        self.assertIn("com.docker.compose.project=${STACK_NAME}", ops_block)

        deploy = (REPO_ROOT / ".github" / "workflows" / "deploy.yml").read_text(encoding="utf-8")
        self.assertIn("DISCORD_CHANNEL_WATCH_ID", deploy)
        self.assertIn("MUNINN_BASE_URL: http://muninn:4000/v1", deploy)
        self.assertIn("/opt/ops/topic-watches", deploy)
        self.assertIn(
            '/tmp/verify_convergence.sh "odin" odin_muninn odin_jev-shim odin_ops odin_qmd',
            deploy,
        )

        for py_file in (REPO_ROOT / "ops").glob("*.py"):
            content = py_file.read_text(encoding="utf-8")
            self.assertNotIn("\u2014", content, f"em dash in {py_file}")
            self.assertNotIn("\u2013", content, f"en dash in {py_file}")


if __name__ == "__main__":
    unittest.main()
