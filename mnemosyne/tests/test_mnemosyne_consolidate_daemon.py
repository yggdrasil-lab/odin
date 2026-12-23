#!/usr/bin/env python3
"""test_mnemosyne_consolidate_daemon.py - Unit tests for standalone Mnemosyne dreaming daemon."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tempfile
import types
from typing import Any
import unittest
from unittest.mock import patch
import urllib.error

SCRIPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import mnemosyne_consolidate_daemon as daemon  # noqa: E402

LLM_TEST_ENV = {
    "MNEMOSYNE_LLM_ENABLED": "true",
    "MNEMOSYNE_LLM_BASE_URL": "http://muninn:4000/v1",
    "MNEMOSYNE_LLM_API_KEY": "sk-test-synthetic-key",
    "MNEMOSYNE_LLM_MODEL": "memory-extract",
}


class _FakeResponse:
    def __init__(self, body: bytes = b"{}", status: int = 200) -> None:
        self._buf = io.BytesIO(body)
        self.status = status

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False


class TestMnemosyneConsolidateDaemon(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.db_path = self.temp_db.name
        self.temp_db.close()

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE working_memory (
                id TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                source TEXT,
                timestamp TEXT,
                session_id TEXT DEFAULT 'default',
                importance REAL DEFAULT 0.5,
                metadata_json TEXT,
                veracity TEXT DEFAULT 'unknown',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                memory_type TEXT DEFAULT 'unknown',
                consolidated_at TEXT,
                recall_count INTEGER DEFAULT 0,
                last_recalled TIMESTAMP DEFAULT NULL,
                valid_until TIMESTAMP DEFAULT NULL,
                superseded_by TEXT DEFAULT NULL,
                scope TEXT DEFAULT 'global'
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE episodic_memory (
                rowid INTEGER PRIMARY KEY AUTOINCREMENT,
                id TEXT NOT NULL,
                content TEXT NOT NULL,
                summary_of TEXT DEFAULT ''
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE consolidated_facts (
                id TEXT PRIMARY KEY,
                subject TEXT NOT NULL,
                predicate TEXT NOT NULL,
                object TEXT NOT NULL,
                confidence REAL DEFAULT 0.5,
                mention_count INTEGER DEFAULT 1,
                first_seen TEXT,
                last_seen TEXT,
                sources_json TEXT,
                veracity TEXT DEFAULT 'unknown',
                superseded_by TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE graph_edges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                target TEXT NOT NULL,
                edge_type TEXT NOT NULL,
                weight REAL DEFAULT 1.0,
                timestamp TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self) -> None:
        if os.path.isfile(self.db_path):
            try:
                os.remove(self.db_path)
            except OSError:
                pass

    def test_sibling_hygiene_module_imports(self) -> None:
        self.assertIsNotNone(daemon.audit_temporal_hygiene)

    def test_clean_llm_json_response(self) -> None:
        raw_fence = '```json\n[{"subject": "Hermes", "predicate": "uses", "object": "Odin"}]\n```'
        parsed = daemon.clean_llm_json_response(raw_fence)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["subject"], "Hermes")

        raw_text = 'Extracted:\n[{"subject": "A", "predicate": "B", "object": "C"}]\nDone.'
        parsed2 = daemon.clean_llm_json_response(raw_text)
        self.assertEqual(len(parsed2), 1)

        raw_malformed = 'Subject: {"subject": "Muninn", "predicate": "proxies", "object": "LiteLLM"}'
        parsed3 = daemon.clean_llm_json_response(raw_malformed)
        self.assertEqual(parsed3[0]["subject"], "Muninn")

    def test_filter_valid_triple(self) -> None:
        valid = {"subject": "Kratos", "predicate": "tracks", "object": "workouts", "confidence": 0.9, "memory_id": "m1"}
        res = daemon.filter_valid_triple(valid)
        self.assertIsNotNone(res)
        self.assertEqual(res[0], "Kratos")
        self.assertEqual(res[3], 0.9)

        self.assertIsNone(daemon.filter_valid_triple({"subject": "this", "predicate": "is", "object": "good"}))
        self.assertIsNone(daemon.filter_valid_triple({"subject": "it", "predicate": "fails", "object": "silently"}))
        self.assertIsNone(daemon.filter_valid_triple({"subject": "Kratos", "predicate": "is", "object": "kratos"}))
        self.assertIsNone(daemon.filter_valid_triple({"subject": "", "predicate": "uses", "object": "test"}))

    def test_generate_fact_id_is_case_insensitive(self) -> None:
        id1 = daemon.generate_fact_id("Alex", "prefers", "dark mode")
        id2 = daemon.generate_fact_id("alex", "PREFERS", "Dark Mode")
        self.assertEqual(id1, id2)
        self.assertTrue(id1.startswith("cf_"))

    def test_dreaming_uses_dreaming_processed_and_preserves_consolidated_at(self) -> None:
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """
            INSERT INTO working_memory (id, content, timestamp, consolidated_at)
            VALUES
                ('wm_101', 'Alex configured Prometheus and Grafana for monitoring.', '2026-11-09T02:00:00Z', NULL),
                ('wm_102', 'Poseidon Browserless runs on port 3000 over overlay.', '2026-11-09T02:30:00Z', NULL),
                ('wm_103', 'Already dreamed memory.', '2026-11-08T12:00:00Z', '2026-11-08T15:00:00Z')
            """
        )
        conn.execute("CREATE TABLE dreaming_processed (memory_id TEXT PRIMARY KEY, dreamed_at TEXT NOT NULL)")
        conn.execute("INSERT INTO dreaming_processed (memory_id, dreamed_at) VALUES ('wm_103', '2026-11-08T16:00:00Z')")
        conn.commit()
        conn.close()

        mock_resp = json.dumps([
            {"memory_id": "wm_101", "subject": "Alex", "predicate": "configured", "object": "Prometheus", "confidence": 0.95},
            {"memory_id": "wm_102", "subject": "Poseidon Browserless", "predicate": "runs_on", "object": "port 3000", "confidence": 0.9},
        ])

        with patch.dict(os.environ, LLM_TEST_ENV, clear=False), patch.object(daemon.LLMCaller, "complete", return_value=mock_resp):
            report = daemon.consolidate_memory_batch(db_path=self.db_path, batch_size=10, chunk_size=5, dry_run=False)

        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["mode"], "commit")
        self.assertEqual(report["items_processed"], 2)
        self.assertEqual(report["facts_created"], 2)
        self.assertGreaterEqual(report["edges_created"], 4)

        conn = sqlite3.connect(self.db_path)
        wm_rows = dict(conn.execute("SELECT id, consolidated_at FROM working_memory").fetchall())
        self.assertIsNone(wm_rows["wm_101"])
        self.assertIsNone(wm_rows["wm_102"])
        self.assertEqual(wm_rows["wm_103"], "2026-11-08T15:00:00Z")

        dreamed = {r[0] for r in conn.execute("SELECT memory_id FROM dreaming_processed").fetchall()}
        self.assertEqual(dreamed, {"wm_101", "wm_102", "wm_103"})
        conn.close()

        # Second pass with recurring fact updates mention_count and confidence
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO working_memory (id, content, timestamp, consolidated_at) VALUES ('wm_104', 'Alex re-verified Prometheus.', '2026-11-09T03:00:00Z', NULL)"
        )
        conn.commit()
        conn.close()

        mock_resp2 = json.dumps([
            {"memory_id": "wm_104", "subject": "Alex", "predicate": "configured", "object": "Prometheus", "confidence": 0.98}
        ])
        with patch.dict(os.environ, LLM_TEST_ENV, clear=False), patch.object(daemon.LLMCaller, "complete", return_value=mock_resp2):
            report2 = daemon.consolidate_memory_batch(db_path=self.db_path, batch_size=10, chunk_size=5, dry_run=False)

        self.assertEqual(report2["items_processed"], 1)
        self.assertEqual(report2["facts_created"], 0)
        self.assertEqual(report2["facts_updated"], 1)

        conn = sqlite3.connect(self.db_path)
        mention_count, confidence, sources_json = conn.execute(
            "SELECT mention_count, confidence, sources_json FROM consolidated_facts WHERE subject = 'Alex'"
        ).fetchone()
        self.assertEqual(mention_count, 2)
        self.assertEqual(confidence, 0.98)
        self.assertEqual(set(json.loads(sources_json)), {"wm_101", "wm_104"})
        conn.close()

    def test_zero_item_run_includes_mode_and_runs_hygiene(self) -> None:
        fake_hygiene = {
            "expired_active_memories": {"count": 1, "repaired": 1},
            "contradiction_clashes": {"count": 0, "repaired": 0},
            "invalid_edges": {"count": 0, "repaired": 0},
        }
        with patch.object(daemon, "audit_temporal_hygiene", return_value=fake_hygiene) as mock_hygiene:
            report_commit = daemon.consolidate_memory_batch(db_path=self.db_path, dry_run=False)
            report_dry = daemon.consolidate_memory_batch(db_path=self.db_path, dry_run=True)

        self.assertEqual(report_commit["mode"], "commit")
        self.assertEqual(report_commit["items_processed"], 0)
        self.assertEqual(report_commit["hygiene_report"], fake_hygiene)
        self.assertEqual(report_dry["mode"], "dry_run")
        self.assertEqual(mock_hygiene.call_args_list[0].kwargs, {"db_path": self.db_path, "repair": True})
        self.assertEqual(mock_hygiene.call_args_list[1].kwargs, {"db_path": self.db_path, "repair": False})

    def test_dry_run_mode_leaves_db_untouched(self) -> None:
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO working_memory (id, content, timestamp, consolidated_at) VALUES ('wm_dry', 'Dry run test', '2026-11-09T01:00:00Z', NULL)"
        )
        conn.commit()
        conn.close()

        mock_resp = json.dumps([{"subject": "DryRun", "predicate": "tests", "object": "Flag", "confidence": 0.9}])
        with patch.dict(os.environ, LLM_TEST_ENV, clear=False), patch.object(daemon.LLMCaller, "complete", return_value=mock_resp):
            report = daemon.consolidate_memory_batch(db_path=self.db_path, batch_size=5, dry_run=True)

        self.assertEqual(report["mode"], "dry_run")
        self.assertEqual(report["triples_extracted"], 1)

        conn = sqlite3.connect(self.db_path)
        self.assertIsNone(conn.execute("SELECT consolidated_at FROM working_memory WHERE id = 'wm_dry'").fetchone()[0])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM dreaming_processed").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM consolidated_facts").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM graph_edges").fetchone()[0], 0)
        conn.close()

    def test_llm_caller_fails_loud_when_api_key_missing(self) -> None:
        env = {
            "MNEMOSYNE_LLM_ENABLED": "true",
            "MNEMOSYNE_LLM_BASE_URL": "http://muninn:4000/v1",
            "MNEMOSYNE_LLM_API_KEY": "",
            "MNEMOSYNE_LLM_MODEL": "memory-extract",
        }
        with patch.dict(os.environ, env, clear=False), self.assertRaises(RuntimeError) as ctx:
            daemon.LLMCaller()
        self.assertIn("MNEMOSYNE_LLM_API_KEY", str(ctx.exception))

    def test_llm_caller_complete_default_max_tokens_and_empty_content_diagnostics(self) -> None:
        captured: dict[str, Any] = {}
        ok_body = json.dumps(
            {
                "model": "memory-extract",
                "choices": [{"finish_reason": "stop", "message": {"content": "  []  "}}],
            }
        ).encode("utf-8")

        def _fake_urlopen_ok(req: Any, timeout: int = 0) -> _FakeResponse:
            captured["payload"] = json.loads(req.data.decode("utf-8"))
            captured["timeout"] = timeout
            return _FakeResponse(body=ok_body, status=200)

        with patch.dict(os.environ, LLM_TEST_ENV, clear=False):
            caller = daemon.LLMCaller()
            with patch("urllib.request.urlopen", side_effect=_fake_urlopen_ok):
                result = caller.complete("extract triples")

        self.assertEqual(result, "[]")
        self.assertEqual(captured["payload"]["max_tokens"], 4096)
        self.assertEqual(captured["payload"]["reasoning_effort"], "low")

        empty_body = json.dumps(
            {
                "model": "synthetic-reasoning-model",
                "choices": [{"finish_reason": "length", "message": {"content": ""}}],
                "usage": {"completion_tokens_details": {"reasoning_tokens": 1024}},
            }
        ).encode("utf-8")

        with patch.dict(os.environ, LLM_TEST_ENV, clear=False):
            caller = daemon.LLMCaller()
            with patch("urllib.request.urlopen", return_value=_FakeResponse(body=empty_body, status=200)):
                with self.assertRaises(RuntimeError) as ctx:
                    caller.complete("extract triples")

        err = str(ctx.exception)
        self.assertIn("model=synthetic-reasoning-model", err)
        self.assertIn("finish_reason=length", err)
        self.assertIn("reasoning_tokens=1024", err)

    def test_repair_vectors_is_idempotent_and_preserves_episodic_links(self) -> None:
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """
            INSERT INTO working_memory (id, content, timestamp, consolidated_at)
            VALUES
                ('wm_ep', 'Migrated into episodic memory', '2026-11-01T00:00:00Z', '2026-11-02T00:00:00Z'),
                ('wm_orphan_1', 'Stamped only by dreaming', '2026-11-03T00:00:00Z', '2026-11-04T00:00:00Z'),
                ('wm_orphan_2', 'Another orphan stamp', '2026-11-05T00:00:00Z', '2026-11-06T00:00:00Z'),
                ('wm_fresh', 'Never consolidated', '2026-11-07T00:00:00Z', NULL)
            """
        )
        conn.execute(
            "INSERT INTO episodic_memory (id, content, summary_of) VALUES ('ep_1', 'Summary row', 'wm_ep, wm_external')"
        )
        conn.commit()
        conn.close()

        class _FakeBeam:
            def __init__(self, db_path: str) -> None:
                self.conn = sqlite3.connect(db_path)

        fake_beam_mod = types.ModuleType("mnemosyne.core.beam")
        fake_beam_mod.BeamMemory = _FakeBeam
        fake_beam_mod.reindex_vectors = lambda _conn, batch_size=64, dry_run=False: {
            "working_memory_reindexed": 4 if not dry_run else 0,
            "episodic_memory_reindexed": 1 if not dry_run else 0,
        }
        fake_core = types.ModuleType("mnemosyne.core")
        fake_core.beam = fake_beam_mod
        fake_root = types.ModuleType("mnemosyne")
        fake_root.core = fake_core

        with patch.dict(
            sys.modules,
            {"mnemosyne": fake_root, "mnemosyne.core": fake_core, "mnemosyne.core.beam": fake_beam_mod},
        ):
            dry = daemon.repair_vectors(db_path=self.db_path, dry_run=True)
            first = daemon.repair_vectors(db_path=self.db_path, dry_run=False)
            second = daemon.repair_vectors(db_path=self.db_path, dry_run=False)

        self.assertEqual(dry["seeded_dreaming_processed"], 3)
        self.assertEqual(dry["cleared_consolidated_at"], 2)
        self.assertEqual(dry["reindexed_vectors"], 0)

        self.assertEqual(first["seeded_dreaming_processed"], 3)
        self.assertEqual(first["cleared_consolidated_at"], 2)
        self.assertEqual(first["reindexed_vectors"], 5)

        self.assertEqual(second["seeded_dreaming_processed"], 0)
        self.assertEqual(second["cleared_consolidated_at"], 0)
        self.assertEqual(second["reindexed_vectors"], 5)

        conn = sqlite3.connect(self.db_path)
        wm_rows = dict(conn.execute("SELECT id, consolidated_at FROM working_memory").fetchall())
        self.assertEqual(wm_rows["wm_ep"], "2026-11-02T00:00:00Z")
        self.assertIsNone(wm_rows["wm_orphan_1"])
        self.assertIsNone(wm_rows["wm_orphan_2"])
        self.assertIsNone(wm_rows["wm_fresh"])
        dreamed = {r[0] for r in conn.execute("SELECT memory_id FROM dreaming_processed").fetchall()}
        self.assertEqual(dreamed, {"wm_ep", "wm_orphan_1", "wm_orphan_2"})
        conn.close()

    def test_notify_discord_bot_api_bounding_and_fail_loud(self) -> None:
        report = {
            "mode": "commit",
            "items_processed": 2,
            "triples_extracted": 3,
            "facts_created": 2,
            "facts_updated": 1,
            "edges_created": 6,
            "edges_updated": 0,
            "hygiene_report": {
                "expired_active_memories": {"repaired": 0},
                "contradiction_clashes": {"repaired": 0},
                "invalid_edges": {"repaired": 0},
            },
            "latency_ms": 12.3,
        }
        calls: list[dict[str, Any]] = []

        def _fake_urlopen(req: Any, timeout: int = 0) -> _FakeResponse:
            calls.append(
                {
                    "url": req.full_url,
                    "method": req.get_method(),
                    "headers": {k.lower(): v for k, v in req.header_items()},
                    "body": json.loads(req.data.decode("utf-8")) if req.data else None,
                    "timeout": timeout,
                }
            )
            if req.get_method() == "GET":
                return _FakeResponse(body=json.dumps({"id": "100000000000000001", "type": 0}).encode("utf-8"), status=200)
            return _FakeResponse(status=200)

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            daemon.send_discord_notification(report, bot_token="bot-tok-test", channel_id="100000000000000001")

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["method"], "GET")
        self.assertEqual(calls[0]["url"], "https://discord.com/api/v10/channels/100000000000000001")
        self.assertEqual(calls[0]["headers"]["authorization"], "Bot bot-tok-test")
        self.assertEqual(calls[0]["headers"]["user-agent"], "Yggdrasil-Mnemosyne/1.0 (DiscordBot)")
        self.assertEqual(calls[0]["timeout"], 15)

        self.assertEqual(calls[1]["method"], "POST")
        self.assertEqual(calls[1]["url"], "https://discord.com/api/v10/channels/100000000000000001/messages")
        self.assertEqual(calls[1]["headers"]["authorization"], "Bot bot-tok-test")
        self.assertEqual(calls[1]["headers"]["content-type"], "application/json")
        self.assertEqual(calls[1]["headers"]["user-agent"], "Yggdrasil-Mnemosyne/1.0 (DiscordBot)")
        self.assertEqual(calls[1]["timeout"], 15)
        self.assertIn("Mnemosyne Dreaming Consolidation", calls[1]["body"]["content"])
        self.assertLessEqual(len(calls[1]["body"]["content"]), 2000)

        oversized = "x" * 2500
        bounded = daemon.bound_discord_content(oversized)
        self.assertEqual(len(bounded), 2000)
        self.assertTrue(bounded.endswith("..."))

        with patch.dict(os.environ, {"DISCORD_BOT_TOKEN": "", "DISCORD_CHANNEL_INFO_ID": "100000000000000001"}, clear=False):
            self.assertEqual(daemon.main(["--db-path", self.db_path, "--notify-discord"]), 1)

        with patch.dict(os.environ, {"DISCORD_BOT_TOKEN": "bot-tok-test", "DISCORD_CHANNEL_INFO_ID": ""}, clear=False):
            self.assertEqual(daemon.main(["--db-path", self.db_path, "--notify-discord"]), 1)

    def test_notify_discord_forum_channel_and_http_error_body(self) -> None:
        report = {
            "mode": "commit",
            "items_processed": 1,
            "triples_extracted": 2,
            "facts_created": 1,
            "facts_updated": 0,
            "edges_created": 2,
            "edges_updated": 0,
            "hygiene_report": {},
            "latency_ms": 8.4,
        }
        calls: list[dict[str, Any]] = []

        def _fake_forum_urlopen(req: Any, timeout: int = 0) -> _FakeResponse:
            calls.append(
                {
                    "url": req.full_url,
                    "method": req.get_method(),
                    "body": json.loads(req.data.decode("utf-8")) if req.data else None,
                    "timeout": timeout,
                }
            )
            if req.get_method() == "GET":
                return _FakeResponse(body=json.dumps({"id": "100000000000000002", "type": 15}).encode("utf-8"), status=200)
            return _FakeResponse(body=b'{"id": "thread-1"}', status=201)

        with patch("urllib.request.urlopen", side_effect=_fake_forum_urlopen):
            daemon.send_discord_notification(report, bot_token="bot-tok-test", channel_id="100000000000000002")

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["method"], "GET")
        self.assertEqual(calls[1]["method"], "POST")
        self.assertEqual(calls[1]["url"], "https://discord.com/api/v10/channels/100000000000000002/threads")
        self.assertTrue(calls[1]["body"]["name"].startswith("Mnemosyne Dreaming - "))
        self.assertLessEqual(len(calls[1]["body"]["name"]), 100)
        self.assertIn("Mnemosyne Dreaming Consolidation", calls[1]["body"]["message"]["content"])

        def _fake_http_error(req: Any, timeout: int = 0) -> _FakeResponse:
            if req.get_method() == "GET":
                return _FakeResponse(body=json.dumps({"id": "100000000000000002", "type": 15}).encode("utf-8"), status=200)
            raise urllib.error.HTTPError(
                req.full_url,
                400,
                "Bad Request",
                hdrs=None,  # type: ignore[arg-type]
                fp=io.BytesIO(b'{"message": "Invalid Form Body", "code": 50035}'),
            )

        with patch("urllib.request.urlopen", side_effect=_fake_http_error), self.assertRaises(RuntimeError) as ctx:
            daemon.send_discord_notification(report, bot_token="bot-tok-test", channel_id="100000000000000002")

        err = str(ctx.exception)
        self.assertIn("HTTP 400", err)
        self.assertIn("Invalid Form Body", err)


if __name__ == "__main__":
    unittest.main()
